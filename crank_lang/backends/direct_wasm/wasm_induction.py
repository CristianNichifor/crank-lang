"""Replace wrapping products of a counted loop's index with running sums.

A private constant stride becomes a running product. Start it at -stride
and add stride immediately before each use, retaining the sum with a tee.
Iteration k then sees k * stride modulo the operand width, also for the
low word of an i64 index. No new locals, loads or branches are needed.
Only spend the extra additions and tees where a projection disappears.
"""
from collections import Counter

from crank_lang.backends.direct_wasm.wasm_code import (
    BLOCK, BR, BR_IF, BR_TABLE, ELSE, END, IF, LOCAL_GET, LOCAL_SET, LOCAL_TEE,
    LOOP, RETURN, UNREACHABLE, _signed_leb,
)
from crank_lang.backends.shared.wasm_binary import const, local_tee


_LOW_WORD = const(0xffffffff, 'i64')
_I32_MUL, _I64_MUL = 0x6c, 0x7e


def _header(code, start):
    """Literal initializers that dominate entry, including a reentered loop."""
    slots = {}
    pos = start - 1
    if pos >= 0 and code[pos][0] == BLOCK:
        pos -= 1
    while pos > 0 and code[pos][0] == LOCAL_SET and code[pos - 1][0] in (0x41, 0x42):
        slots.setdefault(code[pos][1], pos - 1)
        pos -= 2
    return slots


def _projection(code, start, end, counter):
    # get i [i64.const 0xffffffff, i64.and] i32.wrap_i64
    if code[end - 1][0] != 0xa7:
        return None
    source = end - 2
    if (source >= start + 3 and code[source][0] == 0x83
            and code[source - 1][2] == _LOW_WORD):
        source -= 2
    if source > start and code[source][:2] == [LOCAL_GET, counter]:
        return source
    return None


def _exit_arm(code, at, tail):
    """End of the if at `at` when its arm always leaves the loop, else None.

    The arm is straight code closed by a return or by a branch past the
    loop. Inside it label 0 is the if and label 1 the loop, so only a
    label of two or more leaves. An else arm would fall through.
    """
    if code[at][1] != 0x40:
        return None
    for pos in range(at + 1, tail):
        op, label, _ = code[pos]
        if op == END:
            return None
        if op in (BLOCK, LOOP, IF, ELSE, BR_IF, BR_TABLE, UNREACHABLE):
            return None
        if op == RETURN or op == BR:
            if op == BR and label < 2:
                return None
            return pos + 1 if pos + 1 < tail and code[pos + 1][0] == END else None
    return None


def _loop(code, start, stop, uses, edits):
    # The only backedge increments the i64 counter by one. Allow exits
    # and trap guards, but no way to skip a product and reach that edge.
    # An arm that always exits is skipped whole: a product in it does not
    # run once per iteration, so it stays a product.
    tail = stop - 5
    read, one, add, write, back = code[tail:stop]
    counter = read[1]
    if not (read[0] == LOCAL_GET and one[2] == b'\x42\x01' and add[0] == 0x7c
            and write[:2] == [LOCAL_SET, counter] and back[:2] == [BR, 0]):
        return
    slots = _header(code, start)
    if counter not in slots or code[slots[counter]][2] != b'\x42\x00':
        return
    projections, products = {}, {}
    projection = None
    arm = start
    for at in range(start + 1, tail):
        if at <= arm:
            continue
        op, slot, _ = code[at]
        if op in (BLOCK, LOOP, BR, BR_TABLE) or (op == BR_IF and slot == 0):
            return
        if op == IF and (code[at + 1][0] != UNREACHABLE or code[at + 2][0] != END):
            arm = _exit_arm(code, at, tail)
            if arm is None:
                return
            continue
        if op in (LOCAL_SET, LOCAL_TEE) and slot == counter:
            return
        if op == LOCAL_SET and uses[slot] == 2:
            source = _projection(code, start, at, counter)
            if source is not None:
                projections[slot] = (source, at + 1)
        if op not in (_I32_MUL, _I64_MUL) or at < start + 3 or op in products:
            continue
        index, stride = code[at - 2:at]
        # The stride's only uses must be its initializer and this read.
        # Taking over its slot cannot change any other observation.
        if stride[0] != LOCAL_GET or stride[1] not in slots or uses[stride[1]] != 2:
            continue
        begin = at - 2
        if op == _I64_MUL:
            if index[:2] != [LOCAL_GET, counter]:
                continue
        elif index[0] == LOCAL_GET and index[1] in projections:
            projection = projections[index[1]]
        else:
            # The earlier temporary pass may have forwarded the wrap.
            begin = _projection(code, start, at - 1, counter)
            if begin is None:
                continue
            projection = None
        products[op] = (at, begin, stride)

    if _I32_MUL not in products:
        return
    # Each tee costs one instruction. Only reduce the second product
    # when dropping the projection pays for both tees.
    if projection is not None:
        first, last = projection
        edits[first] = (last, [])
    else:
        at, begin, _ = products[_I32_MUL]
        if at - begin == 3:  # inline wrap alone, without a mask
            products.pop(_I64_MUL, None)
    for op, (at, begin, stride) in products.items():
        narrow = op == _I32_MUL
        slot = stride[1]
        literal = slots[slot]
        original = code[literal]
        negated = const(-_signed_leb(original[2]), 'i32' if narrow else 'i64')
        edits[literal] = (literal + 1, [[original[0], None, negated]])
        add = 0x6a if narrow else 0x7c
        edits[begin] = (at + 1, [stride, original, [add, None, bytes((add,))],
                                  [LOCAL_TEE, slot, local_tee(slot)]])


def reduce_products(code):
    """Only visit short, innermost loops. Leave every guard in place."""
    uses = Counter(slot for op, slot, _ in code if LOCAL_GET <= op <= LOCAL_TEE)
    edits = {}
    start, depth = None, 0
    for pos, (op, _, _) in enumerate(code):
        if op == LOOP:
            start, depth = pos, 0
        elif start is not None:
            if op in (BLOCK, IF):
                depth += 1
            elif op == END:
                if depth:
                    depth -= 1
                else:
                    if 12 <= pos - start <= 128:
                        _loop(code, start, pos, uses, edits)
                    start = None
    if not edits:
        return code
    result, pos = [], 0
    for first in sorted(edits):
        result.extend(code[pos:first])
        pos, replacement = edits[first]
        result.extend(replacement)
    result.extend(code[pos:])
    return result
