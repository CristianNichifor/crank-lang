"""Checked scalar Wasm helpers driven by backend_ops semantic plans.

Arguments are already evaluated and valid language values (notably u8: 0..255).
Unsigned values use the corresponding Wasm integer bit pattern. Helpers have no
imports, memory, or calls. `code` leaves one result on the stack and excludes the
function's final end; `locals` excludes parameters. Failed checks trap.

Wasm integer arithmetic wraps and shifts mask counts: these instructions need
explicit language checks. Float arithmetic is IEEE 754 in both the language and
Wasm, division by zero included. Signed rem and trapping float conversions
already have the desired minimum/-1 and truncation semantics.
Reference: https://webassembly.github.io/spec/core/exec/numerics.html
"""
from dataclasses import dataclass
from functools import lru_cache

from crank_lang.backends.shared.backend_ops import CheckKind as C, numeric_type, plan_arithmetic, plan_cast
from crank_lang.backends.direct_wasm.wasm_binary import OP, const, local_get, local_set, local_tee, uleb
from crank_lang.backends.direct_wasm.wasm_code import LOCAL_GET, LOCAL_SET, LOCAL_TEE, UNREACHABLE, _signed_leb, decode


@dataclass(frozen=True)
class Helper:
    params: tuple[str, ...]
    result: str
    locals: tuple[str, ...]
    code: bytes
    # When set, `code` is exactly local.get of each parameter in order followed
    # by these instructions, which use no locals and no checks: a caller may
    # apply them directly to operands already on its stack instead of calling.
    stack_ops: bytes | None = None


@lru_cache(maxsize=None)
def _template(helper):
    """helper.code as literal byte runs alternating with (opcode, local) uses."""
    parts, run = [], b""
    for op, index, raw in decode(helper.code):
        if op in (LOCAL_GET, LOCAL_SET, LOCAL_TEE):
            if op != LOCAL_GET and index < len(helper.params):
                raise ValueError("A numeric helper must not write its parameters")
            parts += [run, (bytes([op]), index)]
            run = b""
        else:
            run += raw
    return tuple(parts), run


def inline(helper, operands, scratch):
    """The helper body for a caller whose locals `operands` hold the arguments.

    An operand may instead be the code of one constant or local.get, which
    then replaces every read of that parameter.

    scratch(i, type) names the caller local standing in for helper local i.
    The operand locals are only read, so the caller may keep using them. The
    code leaves the result on the stack and traps exactly where the call would.
    """
    parts, tail = _template(helper)
    if len(operands) != len(helper.params):
        raise ValueError("Operand count differs from the helper's parameters")
    mapping = list(operands) + [scratch(i, ty) for i, ty in enumerate(helper.locals)]
    out = []
    for i in range(0, len(parts), 2):
        op, index = parts[i + 1]
        source = mapping[index]
        out += [parts[i], source] if isinstance(source, bytes) else [parts[i], op, uleb(source)]
    return b"".join(out) + tail


def failures(category, *args):
    """(trap code, message) of each failing check of the operation, in code order.

    The last entry also stands for every later check."""
    overflow = ("R002", f"Integer overflow for {args[-1]}")
    if category == "sqrt":
        return [("R008", "sqrt requires a nonnegative argument")]
    if category == "arithmetic" and args[0] in {"<<", ">>"}:
        return [("R007", f"Shift amount must be in 0..{numeric_type(args[1]).bits - 1}"), overflow]
    if category == "arithmetic" and args[0] in {"/", "%"}:
        return [("R005", "Division by zero"), overflow]
    return [overflow]


def with_reports(code, reports):
    """`code` with its failing checks replaced by the given trap codes, in order."""
    out, at = [], 0
    for op, _, raw in decode(code):
        if op == UNREACHABLE:
            raw = reports[min(at, len(reports) - 1)]
            at += 1
        out.append(raw)
    return b"".join(out)


def explicit_division(helper, op, type_name):
    """The division with its engine traps spelled out as checks a report can name."""
    ty = numeric_type(type_name)
    w = helper.params[0]
    code = _trap(local_get(1) + _op(f"{w}.eqz"))
    if ty.signed and op == "/" and ty.bits >= 32:  # a narrow division checks its own result
        code += _trap(_compare_const(w, "eq", 0, ty.bounds.lower)
                      + _compare_const(w, "eq", 1, -1) + _op("i32.and"))
    return Helper(helper.params, helper.result, helper.locals, code + helper.code)


def _op(name):
    return OP[name]


def _type(ty):
    return ty.name if ty.signed is None else "i64" if ty.bits == 64 else "i32"


def _c(value, ty):
    if ty.startswith("i"):
        bits = int(ty[1:])
        value = (value + (1 << (bits - 1))) % (1 << bits) - (1 << (bits - 1))
    return const(value, ty)


def _if(condition, yes, no=None, result=None):
    blocktype = {None: 0x40, "i32": 0x7f, "i64": 0x7e}[result]
    return (condition + _op("if") + bytes([blocktype]) + yes
            + (b"" if no is None else _op("else") + no) + _op("end"))


def _trap(condition):
    return _if(condition, _op("unreachable"))


def _binary(ty, op, a=0, b=1):
    return local_get(a) + local_get(b) + _op(f"{ty}.{op}")


def _plain(params, result, ops):
    """A helper whose whole body applies `ops` to its parameters in order."""
    pushes = b"".join(local_get(i) for i in range(len(params)))
    return Helper(params, result, (), pushes + ops, ops)


def _compare_const(ty, op, index, value):
    return local_get(index) + _c(value, ty) + _op(f"{ty}.{op}")


def outside(ty, index):
    """Whether an exact i32 result in a local lies outside a type narrower than 32 bits.

    An unsigned difference below zero, and a u16 product above 2**31, compare as large unsigned values."""
    if ty.signed:
        return local_get(index) + _op(f"i32.extend{ty.bits}_s") + local_get(index) + _op("i32.ne")
    return _compare_const("i32", "gt_u", index, ty.bounds.upper - 1)


def _checked_left_shift(ty, count, lhs, result):
    """Consume the left operand on the stack and leave the checked result."""
    w = _type(ty)
    code = count + _op(f"{w}.shl") + local_set(result)
    if ty.bits < 32:
        # A narrow shift fits the i32 representation, but can leave the type's range.
        bad = outside(ty, result)
    else:
        # Reversing with the matching signedness detects lost value or sign bits.
        suffix = "s" if ty.signed else "u"
        bad = local_get(result) + count + _op(f"{w}.shr_{suffix}") + local_get(lhs) + _op(f"{w}.ne")
    return code + _trap(bad) + local_get(result)


def literal_shift(op, type_name, count, new_local):
    """Return inline code for an in-range raw literal, or None for the helper path."""
    ty = numeric_type(type_name)
    if type(count) is not int or ty.signed is None or not 0 <= count < ty.bits:
        return None
    w = _type(ty)
    immediate = _c(count, w)
    if op == ">>":
        suffix = "s" if ty.signed else "u"
        return immediate + _op(f"{w}.shr_{suffix}")
    if count == 0:
        return b""
    result = new_local()
    if ty.bits < 32:
        return _checked_left_shift(ty, immediate, None, result)
    lhs = new_local()
    return local_tee(lhs) + _checked_left_shift(ty, immediate, lhs, result)


def literal_product(type_name, constant, operand):
    """Checked 64-bit product with a known factor and one captured operand.

    Compute the interval of inputs that fit at compile time. This replaces
    the general overflow check's division with one unsigned comparison.
    """
    ty = numeric_type(type_name)
    factor = _signed_leb(constant)
    if not ty.signed:
        factor %= 1 << 64
    read = operand if isinstance(operand, bytes) else local_get(operand)
    product = read + constant + _op("i64.mul")
    if factor in (0, 1):
        return product

    lower, upper = ty.bounds.lower, ty.bounds.upper - 1
    # Divide the endpoints in order of increasing input, rounding inward.
    # For -1, MIN / -1 exceeds MAX, so clamp the upper endpoint.
    first, last = (lower, upper) if factor > 0 else (upper, lower)
    low = -(-first // factor)
    high = min(upper, last // factor)
    # Subtraction modulo 2**64 maps [low, high] to [0, high - low].
    offset = read if low == 0 else read + _c(low, "i64") + _op("i64.sub")
    return _trap(offset + _c(high - low, "i64") + _op("i64.gt_u")) + product


def _wide_arithmetic(op, ty):
    """Overflow at the type's own width, without a wider integer or floating estimates.

    Multiplication is 64-bit only; addition and subtraction also serve 32 bits."""
    w = _type(ty)
    if op == "*":
        if ty.signed:
            code = b""
            for src, dst in ((0, 2), (1, 3)):
                # abs(MIN) intentionally yields unsigned 2**63, never signed abs.
                code += _if(_compare_const(w, "lt_s", src, 0),
                            _c(0, w) + local_get(src) + _op("i64.sub"),
                            local_get(src), w) + local_set(dst)
            negative = (_binary(w, "xor") + _c(0, w) + _op("i64.lt_s"))
            code += _if(negative, _c(ty.bounds.upper, w),
                        _c(ty.bounds.upper - 1, w), w) + local_set(4)
        else:
            # Unsigned operands are their own magnitudes and the limit is a
            # constant, so the check reads the parameters directly.
            too_large = (local_get(0) + _c(ty.bounds.upper - 1, w) + local_get(1)
                         + _op("i64.div_u") + _op("i64.gt_u"))
            code = _if(_compare_const(w, "ne", 1, 0), _trap(too_large))
            return Helper((w, w), w, (), code + _binary(w, "mul"))
        # If |b| != 0, reject |a| > limit / |b|, using unsigned division.
        too_large = (local_get(2) + local_get(4) + local_get(3)
                     + _op("i64.div_u") + _op("i64.gt_u"))
        code += _if(_compare_const(w, "ne", 3, 0), _trap(too_large))
        # Two operands that each fit in i32 cannot overflow i64, so the
        # common case skips the magnitudes and the division.
        narrow = b"".join(local_get(i) + local_get(i) + _op("i32.wrap_i64")
                          + _op("i64.extend_i32_s") + _op("i64.eq") for i in (0, 1))
        code = _if(narrow + _op("i32.and"), _binary(w, "mul"), code + _binary(w, "mul"), w)
        return Helper((w, w), w, (w, w, w), code)
    instruction = "add" if op == "+" else "sub"
    if not ty.signed:
        if op == "-":
            # Underflow is decided by the operands alone.
            return Helper((w, w), w, (), _trap(_binary(w, "lt_u")) + _binary(w, "sub"))
        code = _binary(w, "add") + local_tee(2) + local_get(0) + _op(f"{w}.lt_u")
        return Helper((w, w), w, (w,), _trap(code) + local_get(2))
    code = _binary(w, instruction) + local_set(2)
    # add: (a^r)&(b^r); sub: (a^b)&(a^r). Negative means overflow.
    first = _binary(w, "xor", 0, 2 if op == "+" else 1)
    second = _binary(w, "xor", 1 if op == "+" else 0, 2)
    bad = first + second + _op(f"{w}.and") + _c(0, w) + _op(f"{w}.lt_s")
    return Helper((w, w), w, (w,), code + _trap(bad) + local_get(2))


def arithmetic(op: str, type_name: str) -> Helper:
    plan = plan_arithmetic(op, type_name)
    ty, w = plan.result, _type(plan.result)
    checks = {check.kind: check for check in plan.checks}
    suffix = "s" if ty.signed else "u"
    if ty.signed is None:
        instruction = {"+": "add", "-": "sub", "*": "mul", "/": "div"}[op]
        return _plain((w, w), w, _op(f"{w}.{instruction}"))
    if C.SHIFT_COUNT in checks:
        # Unsigned comparison rejects negative counts as well as width or above.
        code = _trap(_compare_const(w, "ge_u", 1, checks[C.SHIFT_COUNT].bounds.upper))
        if C.OVERFLOW not in checks:
            return Helper((w, w), w, (), code + _binary(w, f"shr_{suffix}"))
        code += local_get(0) + _checked_left_shift(ty, local_get(1), 0, 2)
        return Helper((w, w), w, (w,), code)
    if C.OVERFLOW in checks:
        instruction = {"+": "add", "-": "sub", "*": "mul"}[op]
        bounds = checks[C.OVERFLOW].bounds
        if ty.bits == 64 or (ty.bits == 32 and op != "*"):
            return _wide_arithmetic(op, ty)
        if ty.bits < 32:
            # Operands of at most 16 bits leave the exact result in 32 bits.
            bad = _binary(w, instruction) + local_set(2) + outside(ty, 2)
            bad = bad.replace(local_set(2) + local_get(2), local_tee(2), 1)
            return Helper((w, w), w, (w,), _trap(bad) + local_get(2))
        extend = _op(f"i64.extend_i32_{suffix}")
        code = (local_get(0) + extend + local_get(1) + extend
                + _op(f"i64.{instruction}") + local_tee(2))
        if ty.signed:
            code = _trap(code + _c(bounds.lower, "i64") + _op("i64.lt_s")) + local_get(2)
        # Unsigned comparison also catches unsigned subtraction underflow and
        # u32 multiplication results that occupy the high half of i64.
        code = _trap(code + _c(bounds.upper - 1, "i64")
                     + _op("i64.gt_s" if ty.signed else "i64.gt_u"))
        return Helper((w, w), w, ("i64",), code + local_get(2) + _op("i32.wrap_i64"))
    if C.DIVISION_ZERO in checks:
        # Wasm div/rem trap on a zero divisor exactly as the language check
        # requires. div_s also traps on MIN/-1 (DIVISION_MIN_NEG_ONE); rem_s
        # returns zero there, the plan's min_neg_one_result.
        instruction = ("div" if op == "/" else "rem") + "_" + suffix
        if C.DIVISION_MIN_NEG_ONE in checks and ty.bits < 32:
            # -128 / -1 is 128, which the i32 division returns without a trap.
            bad = _binary(w, instruction) + local_tee(2) + _c(ty.bounds.upper, w) + _op("i32.eq")
            return Helper((w, w), w, (w,), _trap(bad) + local_get(2))
    else:
        instruction = {"&": "and", "|": "or", "^": "xor"}[op]
    return _plain((w, w), w, _op(f"{w}.{instruction}"))


def cast(source: str, target: str) -> Helper:
    plan = plan_cast(source, target)
    src, dst = plan.operands[0], plan.result
    sw, dw = _type(src), _type(dst)
    code, scratch = b"", ()
    if plan.truncate_before_checks:
        scratch = ("f64",)
        code = local_get(0) + (_op("f64.promote_f32") if sw == "f32" else b"")
        code += _op("f64.trunc") + local_set(1)
    for check in plan.checks:
        if check.kind == C.FLOAT_CAST_RANGE:
            bounds = check.bounds
            valid = (_compare_const("f64", "ge", 1, float(bounds.lower))
                     + _compare_const("f64", "lt", 1, float(bounds.upper))
                     + _op("i32.and") + _op("i32.eqz"))
            code += _trap(valid)
        elif check.kind == C.CAST_NEGATIVE:
            code += _trap(_compare_const(sw, "lt_s", 0, 0))
        elif check.kind == C.CAST_RANGE:
            code += _trap(_compare_const(sw, "lt_s", 0, check.bounds.lower))
            code += _trap(_compare_const(sw, "gt_s", 0, check.bounds.upper - 1))
        elif check.kind == C.CAST_UPPER_BOUND:
            code += _trap(_compare_const(sw, "gt_u", 0, check.bounds.upper - 1))
        else:
            raise ValueError(f"Unsupported cast check: {check.kind}")
    if plan.truncate_before_checks:
        code += local_get(1) + _op(f"{dw}.trunc_f64_{'s' if dst.signed else 'u'}")
        return Helper((sw,), dw, scratch, code)
    ops = b""
    if src.signed is None and dst.signed is None:
        if sw != dw:
            ops = _op("f64.promote_f32" if dw == "f64" else "f32.demote_f64")
    elif dst.signed is None:
        ops = _op(f"{dw}.convert_{sw}_{'s' if src.signed else 'u'}")
    elif sw != dw:
        ops = (_op("i32.wrap_i64") if dw == "i32"
               else _op(f"i64.extend_i32_{'s' if src.signed else 'u'}"))
    if not code:
        return _plain((sw,), dw, ops)
    return Helper((sw,), dw, scratch, code + local_get(0) + ops)


def comparison(op: str, type_name: str) -> Helper:
    ty = numeric_type(type_name)
    names = {"==": "eq", "!=": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge"}
    if op not in names:
        raise ValueError(f"Unsupported comparison: {op!r}")
    name, w = names[op], _type(ty)
    if ty.signed is not None and op not in {"==", "!="}:
        name += "_s" if ty.signed else "_u"
    return _plain((w, w), "i32", _op(f"{w}.{name}"))


def sqrt(type_name: str) -> Helper:
    ty = numeric_type(type_name)
    if ty.signed is not None:
        raise ValueError("sqrt requires a floating-point type")
    w = _type(ty)
    code = _trap(_compare_const(w, "lt", 0, 0.0))
    return Helper((w,), w, (), code + local_get(0) + _op(f"{w}.sqrt"))


def negate(type_name: str) -> Helper:
    ty = numeric_type(type_name)
    if ty.signed is not None:
        raise ValueError("Integer negation requires checked subtraction from zero")
    w = _type(ty)
    return _plain((w,), w, _op(f"{w}.neg"))
