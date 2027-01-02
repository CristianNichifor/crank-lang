"""Last cleanup of a function body in a module without debug data.

tidy() removes what the other passes and the emitter leave behind and never
increases the instruction count. No load, store, call or trap that
can run is removed or moved:
- instructions behind an unconditional branch, return or unreachable, up to
  the end or else that closes their region;
- a block no branch targets, and a branch or return to the point that follows;
- a void if that does nothing except branch to an enclosing label;
- adjacent constant conversions, tests against zero, additions of zero or consecutive offsets,
  products with one or of two i32 constants, a u32 widened only to be compared with a constant
  (unsigned, equal or signed), a mask that keeps every bit of an unsigned subword load, a
  local read back directly behind its write and values pushed only to be
  dropped;
- a redundant backedge branch in counted loops with private constant rotations;
- power-of-two scales on shifted, masked table indices;
- widening a masked table index for an addition immediately truncated to i32;
- subtraction guards for zero-based fixed steps that stay within the remaining length;
- conversions after byte, halfword and word loads and temporary locals in widened sums;
- unsigned interval membership or exclusion on one local, combined into a single test;
- constant distance tests in scan loops, moving the offset to loop entry and exit;
- byte sets on one local within a 32-value window, using an i32 mask;
- comparisons against two literals guarded by complementary conditions;
- byte masks made redundant by an unsigned range guard on a loaded byte;
- unsigned left-shift overflow guards on zero-extended loads with enough spare bits;
- overflow guards in a decimal accumulator limited to ten unsigned i32 inputs;
- signed i32 range checks and sign extensions of the low word of an i64;
- adjacent writes of the same value to two otherwise unwritten locals;
- writes of a local that no instruction reads.

It then drops unused locals and groups the others by type, since
a declaration takes two bytes for each run of equal types. When a function
has more than 128, those used most get the indices that take one byte.

That changes offsets and local indices, so a module that carries line marks,
trap sites or DWARF locations must not use them. Code decode() declines (SIMD
and worker atomics) is returned unchanged.
"""
from collections import Counter

from crank_lang.backends.shared.wasm_binary import const
from crank_lang.backends.direct_wasm.wasm_code import (BLOCK, BR, BR_IF, BR_TABLE, CALL, ELSE, END, GLOBAL_SET, IF,
                                                       LOCAL_GET, LOCAL_SET, LOCAL_TEE, LOOP, MEMORY_COPY,
                                                       MEMORY_FILL, RETURN, UNREACHABLE, Unsupported, _encode_u32,
                                                       _instructions, _leb, _matching_end, _signed_leb, _stack_effect, _straight,
                                                       coalesce_tee_copies)

_OPENERS = (BLOCK, LOOP, IF)
_STRUCTURE = frozenset((BLOCK, LOOP, IF, END, BR, BR_IF, BR_TABLE))
_LEAVES = (UNREACHABLE, BR, BR_TABLE, RETURN)
_DROP = 0x1a
_I32_CONST, _I64_CONST, _I32_EQZ, _I64_EQZ = 0x41, 0x42, 0x45, 0x50
_WRAP, _EXTEND_S, _EXTEND_U = 0xa7, 0xac, 0xad
_ZERO = (b'\x41\x00', b'\x42\x00')
_ONE = (b'\x41\x01', b'\x42\x01')
_I32_MUL, _I64_MUL = 0x6c, 0x7e
_I64_ADD, _I64_SUB, _I64_EQ, _I64_LT_U = 0x7c, 0x7d, 0x51, 0x54
# i32.load, i32.load8_u and i32.load16_u to their zero-extending i64 forms.
_WIDE_LOAD = {0x28: 0x35, 0x2d: 0x31, 0x2f: 0x33}
# i64.load8_s/u, load16_s/u and load32_s/u followed by i32.wrap_i64.
# A full i64.load must still access all eight bytes, even at the end of memory.
_WRAPPED_LOAD = {0x30: 0x2c, 0x31: 0x2d, 0x32: 0x2e, 0x33: 0x2f, 0x34: 0x28, 0x35: 0x28}
_I32_LT_U, _I32_GT_U, _I32_LE_U, _I32_GE_U = 0x49, 0x4b, 0x4d, 0x4f
_I32_ADD, _I32_SUB, _I32_AND, _I32_OR = 0x6a, 0x6b, 0x71, 0x72
_I32_EQ, _I32_NE = 0x46, 0x47
_I32_SHL, _I32_SHR_U, _I64_SHL, _I64_SHR_U = 0x74, 0x76, 0x86, 0x88
# Number of leading zero bits guaranteed by each unsigned subword load.
_SHIFT_ROOM = {0x2d: 24, 0x2f: 16, 0x31: 56, 0x33: 48, 0x35: 32}
_I64_NE, _I64_LT_S, _I64_GT_S, _I64_EXTEND32_S = 0x52, 0x53, 0x55, 0xc4
_I32_MIN_AS_I64 = const(-(1 << 31), 'i64')
_I32_MAX_AS_I64 = const((1 << 31) - 1, 'i64')
# i64 comparisons without a sign and what they are for i32: ne, lt, gt, le and ge.
_INDEX_TESTS = {0x52: 0x47, _I64_LT_U: _I32_LT_U, 0x56: 0x4b, 0x58: 0x4d, 0x5a: 0x4f}
# i64 eq and the signed lt, gt, le and ge of a zero-extended u32 against a constant in
# 0..2**31-1: both sides are non-negative, so the unsigned i32 test gives the same answer.
_WIDENED_TESTS = {0x51: _I32_EQ, _I64_LT_S: _I32_LT_U, _I64_GT_S: _I32_GT_U, 0x57: _I32_LE_U, 0x59: _I32_GE_U}
# i32.and and i64.and to the unsigned subword loads whose result has that many low bits at most.
_I64_AND = 0x83
_LOADED_BITS = {_I32_AND: {0x2d: 8, 0x2f: 16}, _I64_AND: {0x31: 8, 0x33: 16, 0x35: 32}}
_EQUAL_ZERO = {0x46: _I32_EQZ, 0x51: _I64_EQZ}
# add, sub, or and xor of i32 and i64: a zero on the right changes nothing.
_ZERO_IDENTITY = frozenset((_I32_ADD, _I32_SUB, _I32_OR, 0x73, 0x7c, 0x7d, 0x84, 0x85))
_EFFECTS = {_DROP: (1, 0), 0x1b: (3, 1), GLOBAL_SET: (1, 0), 0x01: (0, 0), 0x3f: (0, 1), 0x40: (1, 1),
            MEMORY_COPY: (3, 0), MEMORY_FILL: (3, 0), BR_IF: (1, 0)}


# The second instructions of the pairs _fold() rewrites; the rest pass through.
_FOLDED = _ZERO_IDENTITY | frozenset((LOCAL_SET, LOCAL_TEE, _DROP, _WRAP, _EXTEND_S, _EXTEND_U, 0x46, 0x47, 0x51,
                                         _I32_MUL, _I64_MUL, _I32_AND, _I64_AND, *_INDEX_TESTS,
                                         *_WIDENED_TESTS))


def _op(op):
    return [op, None, bytes((op,))]


def _drop_unreachable(instructions):
    """instructions without those no path reaches in their own region.

    The operand stack is polymorphic after an unconditional exit, so the end
    or else that follows is valid with nothing in between."""
    kept, skipping, depth = [], False, 0
    for item in instructions:
        op = item[0]
        if skipping:
            if op in _OPENERS:
                depth += 1
                continue
            if depth:
                depth -= op == END
                continue
            if op != END and op != ELSE:
                continue
            skipping = False
        kept.append(item)
        if op in _LEAVES:
            skipping = True
    return kept


def _table(raw):
    count, position = _leb(raw, 1)
    labels = []
    for _ in range(count + 1):
        label, position = _leb(raw, position)
        labels.append(label)
    return labels


def _unwrap_blocks(instructions):
    """instructions without the blocks no branch targets; branches that cross
    one count one label fewer."""
    stack, targets, blocks = [], set(), set()
    for at, (op, immediate, raw) in enumerate(instructions):
        if op not in _STRUCTURE:
            continue
        if op in _OPENERS:
            stack.append(at)
            if op == BLOCK and immediate is not None:
                blocks.add(at)
        elif op == END:
            stack.pop()
        elif op == BR or op == BR_IF:
            if immediate < len(stack):
                targets.add(stack[-1 - immediate])
        elif op == BR_TABLE:
            targets.update(stack[-1 - label] for label in _table(raw) if label < len(stack))
    removed = blocks - targets
    if not removed:
        return instructions

    def moved(label):
        return label - sum(stack[-1 - inner] in removed for inner in range(label))

    kept = []
    for at, item in enumerate(instructions):
        op = item[0]
        if op in _OPENERS:
            stack.append(at)
            if at in removed:
                continue
        elif op == END:
            if stack.pop() in removed:
                continue
        elif op == BR or op == BR_IF:
            label = moved(item[1])
            if label != item[1]:
                item = [op, label, bytes((op,)) + _encode_u32(label)]
        elif op == BR_TABLE:
            labels = _table(item[2])
            item = [op, None, bytes((op,)) + _encode_u32(len(labels) - 1)
                    + b''.join(_encode_u32(moved(label)) for label in labels)]
        kept.append(item)
    return kept


# What each instruction with a fixed stack effect adds to the operand stack.
# One lookup answers for most of a function; the rest take the longer way.
_HEIGHT = {op: effect[1] - effect[0] for op in range(0x100)
           if op not in _LEAVES and op not in _OPENERS and op not in (ELSE, END, CALL)
           for effect in (_EFFECTS.get(op) or _stack_effect(op),) if effect is not None}
_HEIGHT.update({op: _EFFECTS[op][1] - _EFFECTS[op][0] for op in (MEMORY_COPY, MEMORY_FILL)})


def _drop_fallthrough(instructions, results, arity):
    """(instructions, freed) without a branch to the end it stands in front
    of, or a return at the end of the function. freed tells whether a branch
    went, which can leave its block without one.

    A branch discards operands below the values it carries and falling through
    does not, so the operand stack must hold exactly those values. An
    instruction with an unknown stack effect ends the pass."""
    last, dropped, freed = len(instructions) - 1, [], False
    frames, height, known = [(BLOCK, 0, results)], 0, _HEIGHT.get
    for at, (op, immediate, _) in enumerate(instructions):
        change = known(op)
        if change is not None:
            height += change
        elif op in _LEAVES:
            opener, entry, values = frames[-1]
            closes = at == last if len(frames) == 1 else instructions[at + 1][0] in (END, ELSE)
            if (closes and height == entry + values
                    and (op == BR and immediate == 0 and opener != LOOP or op == RETURN and len(frames) == 1)):
                dropped.append(at)
                freed |= op == BR
        elif op in _OPENERS:
            if immediate is None:
                break
            height -= op == IF
            frames.append((op, height, int(immediate != 0x40)))
        elif op == ELSE:
            height = frames[-1][1]
        elif op == END:
            _, entry, values = frames.pop()
            height = entry + values
        elif op == CALL:
            pops, pushes = arity(immediate)
            height += pushes - pops
        else:
            break
    if dropped:
        instructions = instructions[:]
        for at in reversed(dropped):
            del instructions[at]
    return instructions, freed


def _fold_interval(out, *, outside=False):
    """Fold x >= lo and x <= hi, or its complement x < lo or x > hi.

    With 0 <= lo <= hi, unsigned (x - lo) <= hi - lo also rejects x below
    lo: the wrapped difference then exceeds hi - lo. Keep the initial read
    or tee. Only a read of that same local may disappear. The rejection
    form has already passed through flatten_or, leaving no branch.
    """
    if outside:
        first, lower, lt, second, upper, test = out[-6:]
        if lt[0] != _I32_LT_U or test[0] != _I32_GT_U:
            return False
    else:
        if out[-2][0] != ELSE or out[-3][0] != _I32_LE_U:
            return False
        first, lower, ge, branch, second, upper, test = out[-9:-2]
        if ge[0] != _I32_GE_U or branch[2] != b'\x04\x7f':
            return False
    if (first[0] not in (LOCAL_GET, LOCAL_TEE) or lower[0] != _I32_CONST
            or second[0] != LOCAL_GET or second[1] != first[1] or upper[0] != _I32_CONST):
        return False
    low, high = _signed_leb(lower[2]), _signed_leb(upper[2])
    if not 0 <= low <= high:
        return False
    replace = 4 if outside else 7
    out[-replace:] = [_op(_I32_SUB), [_I32_CONST, None, const(high - low, 'i32')], test]
    return True


def _fold_i32_rejection(out):
    """Fold x < i32.min or x > i32.max after flatten_or.

    An i64 fits in a signed i32 exactly when sign-extending its low word
    reproduces the original value. Keep both reads, including any initial
    tee, and require the precise signed bounds on the same local.
    """
    first, lower, lt, second, upper, gt = out[-6:]
    if (first[0] not in (LOCAL_GET, LOCAL_TEE) or lower[2] != _I32_MIN_AS_I64
            or lt[0] != _I64_LT_S or second[0] != LOCAL_GET or second[1] != first[1]
            or upper[2] != _I32_MAX_AS_I64 or gt[0] != _I64_GT_S):
        return False
    out[-5:] = [second, _op(_I64_EXTEND32_S), _op(_I64_NE)]
    return True


def _fold_byte_set(out, wide):
    """Use one i32 shift when the members fit in a window of 32 bytes.

    Wasm shifts by x modulo 32. Place each bit at that residue and AND
    the shifted mask with unsigned (x - low) < 32. Within the window
    each residue occurs once. Outside, including below low, the range
    test is zero. Keep the first read or tee for the range test.
    """
    if wide:
        # mask_tests emits x < 64 & wrap(mask >> extend(x)).
        first, bound, lt, bits, read, extend, shift, _ = out[-8:]
        if (bound[2] != const(64, 'i32') or lt[0] != _I32_LT_U or bits[0] != _I64_CONST
                or extend[0] != _EXTEND_U or shift[0] != _I64_SHR_U):
            return False
        mask = _signed_leb(bits[2]) & 0xffffffffffffffff
        size = 8
    else:
        # flatten_or leaves comparisons against higher bytes as an OR chain.
        first, a, eq, read, b, eq2, either, last, c, _ = out[-10:]
        if (eq[0] != _I32_EQ or eq2[0] != _I32_EQ or either[0] != _I32_OR
                or last[0] != LOCAL_GET or last[1] != first[1]
                or not a[0] == b[0] == c[0] == _I32_CONST):
            return False
        mask = 0
        for item in (a, b, c):
            value = _signed_leb(item[2])
            if not 0 <= value < 256: return False
            mask |= 1 << value
        size = 10
    if (first[0] not in (LOCAL_GET, LOCAL_TEE) or read[0] != LOCAL_GET
            or read[1] != first[1] or not mask):
        return False

    low = 0 if mask.bit_length() <= 32 else (mask & -mask).bit_length() - 1
    if mask.bit_length() > low + 32: return False
    # Fold all occupied words onto the low word. At most two are needed.
    words = mask >> (low & ~31)
    narrowed = (words | (words >> 32)) & 0xffffffff
    replacement = [first]
    if low:
        replacement.extend(([_I32_CONST, None, const(low, 'i32')], _op(_I32_SUB)))
    replacement.extend(([_I32_CONST, None, const(32, 'i32')], _op(_I32_LT_U),
                        [_I32_CONST, None, const(narrowed, 'i32')], read, _op(_I32_SHR_U)))
    if sum(len(i[2]) for i in replacement) > sum(len(i[2]) for i in out[-size:]):
        return False
    out[-size:] = replacement
    return True


def _fold_selected_comparison(out):
    """Turn (flag and x op a) or (!flag and x op b) into x op select(a, b, flag).

    Both tests read the same locals, and the alternative operands are
    constants. No load or possibly trapping expression becomes eager.
    Keep the assignment if the first condition also saves the flag.
    """
    (flag, first, x, a, op, otherwise, zero, end,
     either, one, second_else, read, negate, second, y, b, other, last_else, last_zero, close) = out[-20:]
    if (flag[0] not in (LOCAL_GET, LOCAL_TEE) or read[:2] != [LOCAL_GET, flag[1]]
            or negate[0] != _I32_EQZ or x[0] != LOCAL_GET or x != y or op != other
            or not first[2] == either[2] == second[2] == b"\x04\x7f"
            or not otherwise[0] == second_else[0] == last_else[0] == ELSE
            or not zero[2] == last_zero[2] == _ZERO[0] or one[2] != _ONE[0]
            or end[0] != END or close[0] != END
            or not (a[0] == b[0] == _I32_CONST and 0x46 <= op[0] <= 0x4f
                    or a[0] == b[0] == _I64_CONST and 0x51 <= op[0] <= 0x5a)):
        return False
    result = [x, a, b, read, _op(0x1b), op]
    if flag[0] == LOCAL_TEE:
        result.insert(0, [LOCAL_SET, flag[1], bytes((LOCAL_SET,)) + flag[2][1:]])
    out[-20:] = result
    return True


def _fold_shift_guard(out):
    """Remove only a lossless unsigned shift's round-trip overflow check.

    The emitter checks (x << n) >> n != x. A zero-extending load guarantees
    that the high n bits of x are clear when n fits the spare width. Keep
    the load, shift and both local writes until their last reads disappear.
    """
    load, original, count, left, result, back, right, read, compare, branch, _ = out[-11:]
    room = _SHIFT_ROOM.get(load[0])
    if (room is None or original[0] != LOCAL_TEE or result[0] != LOCAL_TEE or original[1] == result[1]
            or read[0] != LOCAL_GET or read[1] != original[1] or branch[2] != b"\x04\x40"
            or count[2] != back[2]):
        return False
    expected = ((_I32_CONST, _I32_SHL, _I32_SHR_U, _I32_NE) if load[0] < 0x30
                else (_I64_CONST, _I64_SHL, _I64_SHR_U, _I64_NE))
    if (count[0], left[0], right[0], compare[0]) != expected or not 0 <= _signed_leb(count[2]) <= room:
        return False
    out[-7:] = [[LOCAL_SET, result[1], bytes((LOCAL_SET,)) + result[2][1:]]]
    return True


def _narrow_index_sum(out):
    """Wrap(k + extend(index)) is i32.add(low(k), index) for either extension.

    Match a complete local read with optional constant shifts and masks.
    In particular, keep the addition wrapping instead of moving a constant
    into a load offset, which would trap on address wraparound.
    """
    if len(out) < 4 or out[-2][0] not in (_EXTEND_S, _EXTEND_U):
        return False
    at = len(out) - 3
    while at >= 3 and out[at][0] in (_I32_SHR_U, _I32_AND) and out[at - 1][0] == _I32_CONST:
        at -= 2
    if out[at][0] != LOCAL_GET or out[at - 1][0] != _I64_CONST:
        return False
    low = _signed_leb(out[at - 1][2]) & 0xffffffff
    out[at - 1] = [_I32_CONST, None, const(low, "i32")]
    out[-2:] = [_op(_I32_ADD)]
    return True


def _scale_extracted_field(out):
    """Fold a power-of-two stride into a bit field and optional row offset.

    ((x >> n) & mask) << k == (x >> (n - k)) & (mask << k)
    when k <= n. The shifted mask clears all newly exposed low bits.
    Distribute the scale over an adjacent constant add in i32 arithmetic,
    retaining the wrapping sum before any memory instruction.
    """
    row = out[-2][0] == _I32_ADD
    start = len(out) - (8 if row else 6)
    if start < 0 or (row and out[start][0] != _I32_CONST):
        return False
    field = start + int(row)
    if (out[field][0] != LOCAL_GET or out[field + 1][0] != _I32_CONST
            or out[field + 2][0] != _I32_SHR_U or out[field + 3][0] != _I32_CONST
            or out[field + 4][0] != _I32_AND):
        return False
    stride = _signed_leb(out[-1][2])
    if stride <= 1 or stride & (stride - 1):
        return False
    shift = (_signed_leb(out[field + 1][2]) & 31) - (stride.bit_length() - 1)
    if shift < 0:
        return False

    def scaled(item):
        return [_I32_CONST, None, const((_signed_leb(item[2]) * stride) & 0xffffffff, "i32")]

    replacement = [scaled(out[start])] if row else []
    replacement.append(out[field])
    if shift:
        replacement.extend(([_I32_CONST, None, const(shift, "i32")], _op(_I32_SHR_U)))
    replacement.extend((scaled(out[field + 3]), _op(_I32_AND)))
    if row:
        replacement.append(_op(_I32_ADD))
    if sum(len(item[2]) for item in replacement) > 1 + sum(len(item[2]) for item in out[start:]):
        return False
    out[start:] = replacement
    return True


def _fold(instructions):
    """instructions with adjacent sequences replaced by shorter ones.
    A label is an instruction of its own, so none can stand between them."""
    read = {item[1] for item in instructions if item[0] == LOCAL_GET}
    out, last = [], len(instructions) - 1
    for at, item in enumerate(instructions):
        op, immediate, _ = item
        if op not in _FOLDED:
            if op == END:
                if (len(out) >= 11 and out[-1][0] == UNREACHABLE and out[-3][0] in (_I32_NE, _I64_NE)
                        and _fold_shift_guard(out)):
                    continue
                if len(out) >= 9 and out[-1][2] == _ZERO[0] and _fold_interval(out):
                    continue
                if (len(out) >= 20 and out[-1][0] == END and out[-2][2] == _ZERO[0]
                        and _fold_selected_comparison(out)):
                    continue
                # A break or continue alone in a void if carries no values:
                # the branch has no operands above the if's stack floor.
                # br_if consumes the same condition and crosses one fewer
                # label. Depth zero would target the if itself.
                if (len(out) >= 2 and out[-1][0] == BR and out[-1][1] > 0
                        and out[-2][2] == b'\x04\x40'):
                    depth = out[-1][1] - 1
                    out[-2:] = [[BR_IF, depth, bytes((BR_IF,)) + _encode_u32(depth)]]
                    continue
            if op == LOCAL_GET and out and out[-1][0] == LOCAL_SET and out[-1][1] == immediate:
                out[-1] = [LOCAL_TEE, immediate, bytes((LOCAL_TEE,)) + out[-1][2][1:]]
                continue
            out.append(item)
            continue
        if op == LOCAL_SET or op == LOCAL_TEE:
            if out and out[-1][0] == LOCAL_GET and out[-1][1] == immediate:
                if op == LOCAL_SET:
                    out.pop()
                continue
            if immediate not in read:
                if op == LOCAL_TEE:
                    continue
                op, item = _DROP, _op(_DROP)
        if not out:
            out.append(item)
            continue
        before, local, raw = out[-1]
        if (op == _I32_ADD and before == _I32_CONST and len(out) >= 3
                and out[-2][0] == _I32_ADD and out[-3][0] == _I32_CONST):
            # Nested fields add two offsets to the same base. Both adds
            # wrap modulo 2**32, unlike a memory instruction's offset.
            offset = (_signed_leb(out[-3][2]) + _signed_leb(raw)) & 0xffffffff
            del out[-3:]
            if offset:
                out.extend(([_I32_CONST, None, const(offset, 'i32')], item))
            continue
        if op == _I32_AND and before == _WRAP and len(out) >= 8 and _fold_byte_set(out, wide=True):
            out.append(item)
            continue
        if op == _I32_OR and len(out) >= 6:
            if before == _I32_EQ and len(out) >= 10 and _fold_byte_set(out, wide=False):
                out.append(_op(_I32_AND))
                continue
            if before == _I32_GT_U and _fold_interval(out, outside=True):
                continue
            if before == _I64_GT_S and _fold_i32_rejection(out):
                continue
        if op == _I32_ADD and before == _I32_MUL and len(out) >= 5 and out[-2][0] == _I32_CONST:
            # set index; get base; get index; const stride; mul; add.
            # Form the offset on the stack, then add the base. Both
            # operations wrap. No memory access or guard moves.
            write, base, index = out[-5:-2]
            if (write[0] == LOCAL_SET and base[0] == index[0] == LOCAL_GET
                    and write[1] == index[1] and base[1] != index[1]):
                tee = [LOCAL_TEE, write[1], bytes((LOCAL_TEE,)) + write[2][1:]]
                out[-5:] = [tee, out[-2], out[-1], base]
        if op == _I64_ADD and before == _EXTEND_U and len(out) >= 4:
            # set byte; get sum; get byte; extend; add. Integer addition
            # commutes, so keep the byte on the stack and read sum last.
            # The next pass can drop the tee if no other read needs it.
            write, total, value = out[-4:-1]
            if (write[0] == LOCAL_SET and total[0] == value[0] == LOCAL_GET
                    and write[1] == value[1] and total[1] != value[1]):
                tee = [LOCAL_TEE, write[1], bytes((LOCAL_TEE,)) + write[2][1:]]
                out[-4:] = [tee, out[-1], total]
        if op == _DROP:
            # Inlined aggregate writes can leave a discarded field address.
            # Only a plain local read and constant offset are free of effects.
            if before == _I32_ADD and len(out) >= 3 and out[-2][0] == _I32_CONST and out[-3][0] == LOCAL_GET:
                del out[-3:]
                continue
            if before == LOCAL_GET or 0x41 <= before <= 0x44:
                out.pop()
                continue
            if before == LOCAL_TEE:
                out[-1] = [LOCAL_SET, local, bytes((LOCAL_SET,)) + raw[1:]]
                continue
        elif op == _WRAP:
            if before == _I64_ADD and _narrow_index_sum(out):
                continue
            if before in _WRAPPED_LOAD:
                # A byte used as a table index only needs its low word.
                narrow = _WRAPPED_LOAD[before]
                out[-1] = [narrow, None, bytes((narrow,)) + raw[1:]]
                continue
            if before == _EXTEND_S or before == _EXTEND_U:
                out.pop()
                continue
            if before == _I64_CONST:
                value = _signed_leb(raw) & 0xffffffff
                out[-1] = [_I32_CONST, None, const(value - (value >> 31 << 32), 'i32')]
                continue
        elif op == _EXTEND_S or op == _EXTEND_U:
            if before in _WIDE_LOAD and op == _EXTEND_U:
                # The address, access width, alignment and offset stay the same.
                wide = _WIDE_LOAD[before]
                out[-1] = [wide, None, bytes((wide,)) + raw[1:]]
                continue
            if before == _WRAP and op == _EXTEND_S:
                out[-1] = _op(_I64_EXTEND32_S)
                continue
            if before == _I32_CONST and (op == _EXTEND_S or _signed_leb(raw) >= 0):
                out[-1] = [_I64_CONST, None, const(_signed_leb(raw), 'i64')]
                continue
        elif op == _I32_MUL or op == _I64_MUL:
            if raw in _ONE:
                out.pop()
                continue
            if (op == _I32_MUL and before == _I32_CONST and len(out) >= 6
                    and out[-2][0] in (_I32_ADD, _I32_AND) and _scale_extracted_field(out)):
                continue
            if op == _I32_MUL and before == _I32_CONST and len(out) > 1 and out[-2][0] == _I32_CONST:
                # A proven literal index scaled by its stride, as in sorted[0].
                # The product wraps modulo 2**32; a zero then drops its add.
                product = (_signed_leb(out[-2][2]) * _signed_leb(raw)) & 0xffffffff
                out[-2:] = [[_I32_CONST, None, const(product, 'i32')]]
                continue
        elif (op in _LOADED_BITS and before in (_I32_CONST, _I64_CONST) and len(out) > 1
              and out[-2][0] in _LOADED_BITS[op]):
            # A zero-extending load leaves no bit above its width, so a mask
            # that keeps every bit of that width changes nothing. The load stays.
            kept = (1 << _LOADED_BITS[op][out[-2][0]]) - 1
            if _signed_leb(raw) & kept == kept:
                out.pop()
                continue
        elif (op in _WIDENED_TESTS and before == _I64_CONST and len(out) > 1 and out[-2][0] == _EXTEND_U
              and 0 <= _signed_leb(raw) < 1 << 31):
            if op == 0x51 and raw == _ZERO[1]:
                out[-2:] = [_op(_I32_EQZ)]
                continue
            out[-2:] = [[_I32_CONST, None, const(_signed_leb(raw), 'i32')]]
            item = _op(_WIDENED_TESTS[op])
        elif op in _INDEX_TESTS:
            # A checked usize increment traps when the sum is below one.
            # Zero is the only unsigned value below one, even after wrap.
            if op == _I64_LT_U and raw == _ONE[1]:
                if len(out) > 1 and out[-2][0] == _EXTEND_U:
                    out[-2:] = [_op(_I32_EQZ)]
                else:
                    out[-1] = _op(_I64_EQZ)
                continue
            # A widened u32 against a constant that an i32 holds.
            if before == _I64_CONST and len(out) > 1 and out[-2][0] == _EXTEND_U and 0 <= _signed_leb(raw) < 1 << 31:
                out[-2:] = [[_I32_CONST, None, const(_signed_leb(raw), 'i32')]]
                item = _op(_INDEX_TESTS[op])
        elif raw in _ZERO:
            if op in _EQUAL_ZERO:
                out[-1] = _op(_EQUAL_ZERO[op])
                continue
            if op in _ZERO_IDENTITY or (op == 0x47 and at < last and instructions[at + 1][0] in (IF, BR_IF)):
                out.pop()
                continue
        out.append(item)
    return out


_BYTE_MASK = const(255, 'i32') + b'\x71'  # i32.and


def _rejects_byte(instructions, at, read):
    """Does a true range test exit before the only read of the difference?"""
    if instructions[at][0] == BR_IF:
        return True
    if instructions[at][1] == 0x7f:
        # A short-circuit OR first turns a rejected byte into true,
        # skipping the other test before entering the handler.
        if (at + 2 >= read or instructions[at + 1][2] != _ONE[0]
                or instructions[at + 2][0] != ELSE):
            return False
        end = _matching_end(instructions, at)
        if end is None or end + 1 >= read:
            return False
        at = end + 1
    # In both forms, the rejecting arm of a void if must leave the
    # enclosing region. No nested branch may bypass its final exit.
    if instructions[at][2] != b"\x04\x40":
        return False
    depth = 0
    for pos in range(at + 1, read):
        op, label, _ = instructions[pos]
        if op in _OPENERS:
            depth += 1
        elif op == END:
            if not depth:
                exit_op, target, _ = instructions[pos - 1]
                return exit_op == BR and target > 0
            depth -= 1
        elif op == BR_TABLE or (op == ELSE and not depth) or (op in (BR, BR_IF) and label == depth):
            return False  # A branch to the handler's own end could reach the read.
    return False


def _reuse_delimiter(instructions, at, reads, low, remove, replace):
    """Reuse the unmasked difference in the first test of a rejecting arm.

    Subtracting low from both sides preserves equality modulo 2**32, even
    when the delimiter is below the range. No write can intervene between
    the subtraction and the handler's first instruction.
    """
    saved, digit = instructions[at - 8], instructions[at - 3]
    if (saved[0] != LOCAL_TEE or reads.get(saved[1]) != at + 1
            or instructions[at][2] != b"\x04\x40" or at + 3 >= len(instructions)):
        return
    literal = instructions[at + 2]
    if literal[0] != _I32_CONST or instructions[at + 3][0] not in (_I32_EQ, _I32_NE):
        return
    delimiter = _signed_leb(literal[2])
    if not 0 <= delimiter <= 255:
        return
    adjusted = const(delimiter - low, 'i32')
    if len(digit[2]) + len(adjusted) > len(saved[2]) + len(instructions[at + 1][2]) + len(literal[2]):
        return
    remove.add(at - 8)
    replace[at + 1] = [LOCAL_GET, digit[1], bytes((LOCAL_GET,)) + digit[2][1:]]
    replace[at + 2] = [_I32_CONST, None, adjusted]


def _guarded_bytes(instructions):
    """Remove a byte mask from (byte - low) & 255 > span before an exit.

    A byte below low wraps to at least 256 - low with the mask, and to
    an even larger unsigned value without it. Both take the branch when
    low + span fits in a byte. Only the rejected value can differ, so the
    tee's sole read must be confined to the fallthrough before the next
    enclosing end or else. No branch can enter the middle of that region.
    A delimiter comparison can then use the same difference in the handler
    with a correspondingly adjusted constant.
    """
    reads = {}
    for at, (op, slot, _) in enumerate(instructions):
        if op == LOCAL_GET:
            reads[slot] = at if slot not in reads else -1
    ends, remove, replace = [len(instructions)], set(), {}
    for at in range(len(instructions) - 1, -1, -1):
        op = instructions[at][0]
        if op == END:
            ends.append(at)
        elif op == ELSE:
            ends[-1] = at
        elif op in _OPENERS:
            ends.pop()
        if op in (BR_IF, IF) and at >= 8 and instructions[at - 1][0] == _I32_GT_U:
            byte, low, sub, mask, bit_and, tee, span = instructions[at - 8:at - 1]
            if byte[0] == LOCAL_TEE and at >= 9:
                byte = instructions[at - 9]  # The handler may also need the original byte.
            if (byte[0] == 0x2d and low[0] == _I32_CONST and sub[0] == _I32_SUB
                    and mask[2] + bit_and[2] == _BYTE_MASK and tee[0] == LOCAL_TEE
                    and span[0] == _I32_CONST and at < reads.get(tee[1], -1) < ends[-1]):
                start, width = _signed_leb(low[2]), _signed_leb(span[2])
                if (start >= 0 and width >= 0 and start + width < 256
                        and _rejects_byte(instructions, at, reads[tee[1]])):
                    remove.update((at - 5, at - 4))
                    _reuse_delimiter(instructions, at, reads, start, remove, replace)
    return [replace.get(at, item) for at, item in enumerate(instructions) if at not in remove] if remove else instructions


def _tidied(instructions, results, arity):
    instructions = _drop_unreachable(instructions)
    gets = sum([item[0] == LOCAL_GET for item in instructions])
    freed = False
    while True:
        unwrapped = _unwrap_blocks(instructions)
        if unwrapped is instructions:
            if freed:
                return instructions
        else:
            # An exit can now stand in front of code its block hid.
            instructions = _drop_unreachable(unwrapped)
        while True:
            instructions = _fold(instructions)
            # Only a dropped read can leave another local unread.
            before, gets = gets, sum([item[0] == LOCAL_GET for item in instructions])
            if gets == before:
                break
        # Only a dropped branch can leave another block without one, and only
        # a block that goes brings instructions together that could fold.
        instructions, freed = _drop_fallthrough(instructions, results, arity)
        if not freed:
            return instructions


def _fixed_step_guards(code):
    """Prove index <= length at the loop head and at its only normal exit.

    The adjacent zero write dominates the first iteration. The body runs
    only for length - index >= step and cannot write either operand until
    its single increment. Thus index + step cannot wrap or exceed length.
    No intervening block, branch target or other path can repeat the step.
    """
    remove = set()
    for loop, (op, _, raw) in enumerate(code):
        if (op != LOOP or raw != b"\x03\x40" or loop < 3 or loop + 19 >= len(code)
                or code[loop - 1][2] != b"\x02\x40" or code[loop - 3][2] != _ZERO[1]):
            continue
        guard = code[loop + 1:loop + 7]
        length, index = guard[:2]
        if (length[0] != LOCAL_GET or index[0] != LOCAL_GET or length[1] == index[1]
                or code[loop - 2][:2] != [LOCAL_SET, index[1]]
                or [item[2] for item in guard[2:]] != [b"\x54", b"\x04\x40", b"\x00", b"\x0b"]):
            continue
        width = code[loop + 10]
        if (code[loop + 7:loop + 9] != guard[:2] or code[loop + 9][0] != _I64_SUB
                or width[0] != _I64_CONST or _signed_leb(width[2]) <= 0
                or code[loop + 11][0] != _I64_LT_U or code[loop + 12][:2] != [BR_IF, 1]):
            continue
        for at in range(loop + 13, len(code) - 3):
            kind, slot, _ = code[at]
            if kind in _STRUCTURE or kind in _LEAVES or kind == ELSE:
                break
            if kind not in (LOCAL_SET, LOCAL_TEE) or slot not in (index[1], length[1]):
                continue
            if (at >= loop + 16 and code[at - 3] == index and code[at - 2] == width
                    and code[at - 1][0] == _I64_ADD and kind == LOCAL_SET and slot == index[1]
                    and code[at + 1][:2] == [BR, 0] and code[at + 2][0] == code[at + 3][0] == END):
                remove.update(range(loop + 1, loop + 7))
                if code[at + 4:at + 10] == guard:
                    remove.update(range(at + 4, at + 10))
            break
    return [item for i, item in enumerate(code) if i not in remove] if remove else code


def _hoist_distance(code, byte_budget):
    """Keep start + width instead of start in a scanner's private snapshot.

    The snapshot dominates a block containing just the loop. Its only reads
    are i - start == width in the loop and i == start immediately after.
    Both equalities hold modulo 2**64, even if adding width wraps. The first
    becomes i == limit and the second i + width == limit. Leave every
    underflow guard alone (an extra read of start rules this out).
    """
    loop = uses = None
    for at, (op, _, _) in enumerate(code):
        if op == LOOP:
            loop = at
        if (op != _I64_SUB or loop is None or loop < 3 or not 2 < at - loop < 128
                or at + 2 >= len(code) or code[at + 2][0] != _I64_EQ):
            continue
        index, start = code[at - 2:at]
        width = code[at + 1]
        # A small positive width keeps the extra code to three bytes.
        if (index[0] != LOCAL_GET or start[0] != LOCAL_GET or index[1] == start[1]
                or width[0] != _I64_CONST or len(width[2]) != 2 or not 4 <= width[2][1] <= 63
                or code[loop - 1][2] != b'\x02\x40' or code[loop][2] != b'\x03\x40'):
            continue
        save = loop - 2
        # A scanner may zero its accumulator after taking the snapshot.
        if save >= 3 and code[save][0] == LOCAL_SET and code[save - 1][2] in _ZERO:
            save -= 2
        if code[save][:2] != [LOCAL_SET, start[1]] or code[save - 1] != index:
            continue
        stop = _matching_end(code[loop:loop + 128], 0)
        if stop is None:
            continue
        end = loop + stop
        if (end <= at + 2 or end + 4 >= len(code)
                or code[end - 1][:2] != [BR, 0] or code[end + 1][0] != END
                or code[end + 2] != index or code[end + 3] != start or code[end + 4][0] != _I64_EQ):
            continue
        if uses is None:
            uses = Counter(slot for op, slot, _ in code if LOCAL_GET <= op <= LOCAL_TEE)
        if uses[start[1]] != 3:
            continue
        if sum(len(item[2]) for item in code) + 3 > byte_budget:
            break
        advance = [width, _op(_I64_ADD)]
        return (code[:save] + advance + code[save:at] + code[at + 2:end + 3]
                + advance + code[end + 3:])
    return code


# A zero store must dominate entry to the loop. In particular, a store
# before ELSE belongs to the opposite arm, even if no END intervenes.
_CONTROL_BOUNDARIES = _STRUCTURE | {ELSE, RETURN, UNREACHABLE}
_TEN = const(10, "i64")
_TENTH_MAX = const(((1 << 64) - 1) // 10, "i64")
_TRAP_IF = b"\x04\x40\x00\x0b"


def _bounded_accumulator(code):
    """Drop only the overflow traps in a ten-step unsigned decimal loop.

    Both locals start at zero. Each step rejects count == 10 before
    value = value * 10 + extend_u(input), then increments count once.
    Even ten arbitrary u32 inputs give at most (2**32-1) * 1111111111,
    below 2**64. No assumptions about the input's digits are needed.
    """
    loop = None
    for at, (op, _, raw) in enumerate(code):
        if op == LOOP:
            loop = at
        if (raw != _TENTH_MAX or loop is None or loop < 5 or not 8 <= at - loop <= 128
                or at + 26 >= len(code) or code[loop][2] != b"\x03\x40"
                or code[loop - 1][2] != b"\x02\x40"):
            continue
        # The three trap sites must be adjacent, with exactly these
        # operand widths, local identities and branch bodies.
        read, _, *multiply_check = code[at - 1:at + 5]
        product = code[at + 5:at + 8]
        inputs = code[at + 8:at + 11]
        add, save, compare, *add_check = code[at + 11:at + 18]
        advance = code[at + 18:at + 21]
        increment, *count_check = code[at + 21:at + 26]
        # Addition compares the result with whichever operand was saved.
        # Keep the temporary write, including any uses after the loop.
        operand, widen = inputs[1:] if inputs[0][0] == LOCAL_TEE else inputs[:2]
        saved = inputs[0] if inputs[0][0] == LOCAL_TEE else inputs[-1]
        value, count = read[1], advance[0][1]
        if (read[0] != LOCAL_GET or product[0] != read or product[1][2] != _TEN or product[2][0] != _I64_MUL
                or operand[0] != LOCAL_GET or widen[0] != _EXTEND_U or saved[0] != LOCAL_TEE
                or add[0] != _I64_ADD or save[:2] != [LOCAL_TEE, value] or compare[:2] != [LOCAL_GET, saved[1]]
                or advance[0][0] != LOCAL_GET or advance[1][2] != _ONE[1] or advance[2][0] != _I64_ADD
                or increment[:2] != [LOCAL_TEE, count] or len({value, saved[1], count}) != 3
                or any(b"".join(row[2] for row in check) != test + _TRAP_IF
                       for check, test in ((multiply_check, b"\x56"), (add_check, b"\x54"), (count_check, b"\x50")))):
            continue
        # Require a straight-line preheader with both zero stores, then
        # a linear loop prefix whose conditional exits leave the loop.
        state = {count, value}
        initial = set()
        for pos in range(loop - 2, max(0, loop - 18), -1):
            kind, slot, _ = code[pos]
            if kind in _CONTROL_BOUNDARIES:
                break
            if kind in (LOCAL_SET, LOCAL_TEE) and slot in state:
                if kind != LOCAL_SET or code[pos - 1][2] != _ZERO[1]:
                    break
                initial.add(slot)
                if initial == state:
                    break
        if initial != state:
            continue
        guard = loop + 1
        while guard < at and code[guard][0] != IF:
            kind, slot, _ = code[guard]
            if (kind in _CONTROL_BOUNDARIES and not (kind == BR_IF and slot > 0)
                    or kind in (LOCAL_SET, LOCAL_TEE) and slot in state):
                break
            guard += 1
        # No branch in the rejection handler may bypass its return.
        if (guard < loop + 4 or guard >= at - 3 or code[guard][2] != b"\x04\x40"
                or code[guard - 3] != advance[0] or code[guard - 2][2] != _TEN
                or code[guard - 1][0] != _I64_EQ or code[at - 2][0] != END
                or code[at - 3][0] != RETURN or not _straight(code, guard + 1, at - 3)):
            continue
        # Only a straight-line suffix can reach the same header again.
        tail = at + 26
        while tail < min(len(code), at + 48):
            kind, slot, _ = code[tail]
            if kind in _CONTROL_BOUNDARIES or kind in (LOCAL_SET, LOCAL_TEE) and slot in state:
                break
            tail += 1
        if tail + 1 >= len(code) or code[tail][:2] != [BR, 0] or code[tail + 1][0] != END:
            continue

        def store(slot):
            return [LOCAL_SET, slot, bytes((LOCAL_SET,)) + _encode_u32(slot)]

        return (code[:at - 1] + product + inputs + [add, store(value)]
                + advance + [store(count)] + code[at + 26:])
    return code


def tidy(code, params, results, locals_, arity):
    """(code, locals) without the leftovers the module comment lists.

    params and results count what the function takes and returns; arity(index)
    is what a call pops and pushes."""
    try:
        # _drop_unreachable() starts _tidied() with a list of its own.
        instructions = _instructions(code)
    except Unsupported:
        return code, locals_
    original_count = len(instructions)
    instructions = _tidied(instructions, results, arity)
    if _BYTE_MASK in code:
        instructions = _guarded_bytes(instructions)
    if b'\x42\x01\x7c\x21' in code and b'\x6c' in code and b'\xa7' in code:
        from crank_lang.backends.direct_wasm.wasm_induction import reduce_products
        instructions = reduce_products(instructions)
    if len(locals_) > 1:
        instructions = coalesce_tee_copies(instructions, params)
    # Spend only savings already made in this function. The inner loop
    # loses two instructions at a cost of two at entry and two on exit.
    if len(instructions) + 2 <= original_count and b'\x7d\x42' in code and b'\x03\x40' in code:
        instructions = _hoist_distance(instructions, len(code))
    if b"\x54\x04\x40\x00\x0b" in code and b"\x7d\x42" in code:
        instructions = _fixed_step_guards(instructions)
    if _TENTH_MAX in code:
        instructions = _bounded_accumulator(instructions)
    if b'\x42\x01\x7c\x21' in code and any(op in code for op in (0x77, 0x78, 0x89, 0x8a)):
        from crank_lang.backends.direct_wasm.wasm_induction import latch_rotation_loop
        instructions = latch_rotation_loop(instructions, _HEIGHT)
    return _compact_locals(instructions, params, locals_)


_TYPE_ORDER = {'i32': 0, 'i64': 1, 'f32': 2, 'f64': 3, 'v128': 4}


def _compact_locals(instructions, params, locals_):
    """(code, locals) with unused locals dropped and the others regrouped.

    Every local a function declares starts at zero, wherever it stands, so
    only the index changes. Parameters keep theirs."""
    uses = Counter([local for op, local, _ in instructions if LOCAL_GET <= op <= LOCAL_TEE and local >= params])

    def grouped(slots):
        return sorted(slots, key=lambda slot: (_TYPE_ORDER[locals_[slot - params]], slot))

    ranked = sorted(uses, key=lambda slot: (-uses[slot], slot))
    short = max(128 - params, 0)
    order = grouped(ranked[:short]) + grouped(ranked[short:])
    if order == list(range(params, params + len(locals_))):
        return _encode_locals(instructions, None), locals_
    renamed = {}
    for index, slot in enumerate(order, params):
        encoded = _encode_u32(index)
        for op in (LOCAL_GET, LOCAL_SET, LOCAL_TEE):
            renamed[op, slot] = bytes((op,)) + encoded
    return _encode_locals(instructions, renamed), tuple([locals_[slot - params] for slot in order])


def _encode_locals(instructions, renamed):
    """Emit the final bytes. The pruning trial records call sites here."""
    if renamed is None:
        return b''.join([item[2] for item in instructions])
    return b''.join([renamed.get((op, local), raw) if LOCAL_GET <= op <= LOCAL_TEE else raw
                     for op, local, raw in instructions])
