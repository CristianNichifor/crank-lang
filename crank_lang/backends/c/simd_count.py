"""Recognize and count byte equality lanes without materializing an integer mask."""
import re

from crank_lang.frontend.frontend import Ty, core_module_path
from crank_lang.frontend.generic_data import valid_vector_shape


U32 = Ty("u32")
SIZE = Ty("usize")


def _bundled(fn, operation):
    if (not fn or not fn.attrs.get("core_module") or core_module_path(fn.token) != "simd_mask"
            or fn.attrs.get("using")):
        return False
    if operation == "flag":
        return re.fullmatch(r"m[0-9]+__flag", fn.value) is not None
    return (bool(fn.attrs.get("specialization_identity"))
            and re.fullmatch(rf"m[0-9]+__{operation}__ct_[0-9]+", fn.value) is not None)


def _function(fn, operation, parameters, result):
    if not _bundled(fn, operation) or fn.attrs["return"] != result:
        return False
    params = fn.attrs["params"]
    return ([(p.value, p.attrs["type"]) for p in params] == parameters
            and not any(p.attrs["mutable"] or p.attrs.get("readonly") for p in params))


def _form(node, calls):
    """Match the lowered bodies and collect the actual helpers called by each."""
    k, v, attrs = node.kind, node.value, node.attrs
    if (attrs.get("else") or k not in {"call", "record", "cast", "bind", "binary", "simd", "literal",
                                      "index", "if", "while", "assign", "name", "member", "return"}):
        return None
    children = node.children
    if k == "call":
        name = attrs.get("callee")
        if (not name or "indirect" in attrs or not children or children[0].kind != "name"
                or children[0].value != name):
            return None
        match = re.fullmatch(r"m[0-9]+__([a-z_]+?)(?:__ct_[0-9]+)?", name)
        v = match[1] if match else name
        calls[v] = name
        children = children[1:]
    elif k == "record":
        if children or list(attrs.get("fields", ())) != ["bits"]:
            return None
        children = [attrs["fields"]["bits"]]
    elif k == "cast":
        v = attrs["type"]
    elif k == "bind":
        v = (v, attrs["resolved"])
    return (k, v, *(_form(c, calls) for c in children), *(_form(c, calls) for c in attrs.get("body", ())))


def _returns(fn, expected, calls):
    return len(fn.children) == 1 and _form(fn.children[0], calls) == ("return", None, expected)


def byte_equality(fn, ir, vector, shape):
    """Check equal and both dependencies, including the mask field constructor."""
    mask = fn.attrs["return"]
    record = ir.records.get(mask.name)
    if (not _function(fn, "equal", [("a", vector), ("b", vector)], mask)
            or not record or core_module_path(record.token) != "simd_mask"
            or record.attrs.get("type_arguments") != (vector,)
            or [(p.value, p.attrs["type"]) for p in record.children] != [("bits", U32)]):
        return False
    calls = {}
    i, bits = ("name", "i"), ("name", "bits")
    array = Ty("array", shape.elem, shape.size)
    limit = ("cast", SIZE, ("literal", shape.size))
    test = ("binary", "==", ("index", None, ("name", "left"), i), ("index", None, ("name", "right"), i))
    update = ("assign", "=", bits, ("binary", "|", bits, ("call", "flag", i)))
    loop = ("while", None, ("binary", "<", i, limit), ("if", None, test, update),
            ("assign", "+=", i, ("literal", 1)))
    if [_form(n, calls) for n in fn.children] != [
            ("bind", ("left", array), ("simd", "to_array", ("name", "a"))),
            ("bind", ("right", array), ("simd", "to_array", ("name", "b"))),
            ("bind", ("bits", U32), ("literal", 0)),
            ("if", None, ("literal", True), ("bind", ("i", SIZE), ("literal", 0)), loop),
            ("return", None, ("call", "make", bits))]:
        return False
    flag, make = (ir.functions.get(calls[k]) for k in ("flag", "make"))
    return (_function(flag, "flag", [("i", SIZE)], U32)
            and _returns(flag, ("binary", "<<", ("cast", U32, ("literal", 1)), ("cast", U32, i)), calls)
            and _function(make, "make", [("bits", U32)], mask)
            and _returns(make, ("record", mask.name, bits), calls))


def _counts(fn, ir, mask, width):
    calls = {}
    popcount = ("call", "int.count_ones", ("call", "bitmask", ("name", "mask")))
    if (not _function(fn, "count", [("mask", mask)], SIZE)
            or not _returns(fn, ("cast", SIZE, popcount), calls)):
        return False
    bitmask = ir.functions.get(calls["bitmask"])
    clipped = ("binary", "&", ("member", "bits", ("name", "mask")), ("call", "active_bits"))
    if (not _function(bitmask, "bitmask", [("mask", mask)], U32)
            or not _returns(bitmask, clipped, calls)):
        return False
    active = ir.functions.get(calls["active_bits"])
    shift = ("cast", U32, ("binary", "-", ("literal", 32), ("cast", SIZE, ("literal", width))))
    return (_function(active, "active_bits", [], U32)
            and _returns(active, ("binary", ">>", ("literal", 0xffffffff), shift), calls))


def _direct_helper(backend, node, operation, arity):
    if (node.kind != "call" or "indirect" in node.attrs or len(node.children) != arity + 1
            or node.children[0].kind != "name"):
        return None
    name = node.children[0].value
    if node.attrs.get("callee") != name or name in backend.external_functions:
        return None
    fn = backend.ir.functions.get(name)
    if not _bundled(fn, operation) or node.attrs.get("resolved") != fn.attrs["return"]:
        return None
    return fn


def emit_count(backend, call):
    """Only direct count(equal(a, b)) is eligible. Keep the two by-value snapshots."""
    count = _direct_helper(backend, call, "count", 1)
    if count is None:
        return None
    arg = call.children[1]
    equal = _direct_helper(backend, arg, "equal", 2)
    if equal is None:
        return None
    # A mutable call argument can lack a resolved value type. Only inspect
    # operands once both bundled callees have been identified.
    operands = arg.children[1:]
    vector = operands[0].attrs.get("resolved")
    if vector is None or operands[1].attrs.get("resolved") != vector:
        return None
    record = backend.ir.records.get(vector.name)
    shape = record.attrs.get("simd_shape") if record else None
    if (not shape or not valid_vector_shape(shape) or shape.size not in (16, 32)
            or shape.elem.name not in {"u8", "i8"}
            or not byte_equality(equal, backend.ir, vector, shape)
            or not _counts(count, backend.ir, equal.attrs["return"], shape.size)):
        return None

    values = backend.eager(operands)
    result = backend.temporary(SIZE, "0")
    backend.line("#if defined(__clang__) && !defined(__wasm__)")
    backend.line("#if __has_builtin(__builtin_reduce_add)")
    backend.line("#define UNI_USE_BYTE_COUNT 1")
    backend.line("#endif")
    backend.line("#endif")
    backend.line("#ifdef UNI_USE_BYTE_COUNT")
    backend.line("#undef UNI_USE_BYTE_COUNT")
    # Comparison bytes are zero or all ones. Add at most two contributions
    # per lane before one horizontal sum. Even a signed byte holds 32.
    blocks = []
    for start in range(0, shape.size, 16):
        x, y = backend.native_vector_inputs(backend.ctype(shape.elem), *values, start=start)
        blocks.append(f"(({x} == {y}) & 1)")
    backend.line(f"{result} = __builtin_reduce_add({' + '.join(blocks)});")
    backend.line("#else")
    mask = f"{backend.function_symbols[equal.value]}({', '.join(values)})"
    backend.line(f"{result} = {backend.function_symbols[count.value]}({mask});")
    backend.line("#endif")
    return result
