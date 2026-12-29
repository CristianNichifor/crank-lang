"""Reduce wrapping products and combine counted-loop increments and tests.

A private constant stride becomes a running product. Start it at -stride
and add stride immediately before each use, retaining the sum with a tee.
Iteration k then sees k * stride modulo the operand width, also for the
low word of an i64 index. No new locals, loads or branches are needed.
Only spend the extra additions and tees where a projection disappears.

Forward private literal operands into a balanced, straight-line loop. The
removed initializers pay for a separate first test before the loop. Each
next test then consumes the increment directly and branches back on success.
"""
from collections import Counter

from crank_lang.backends.direct_wasm.wasm_code import (
    BLOCK, BR, BR_IF, BR_TABLE, END, IF, LOCAL_GET, LOCAL_SET, LOCAL_TEE,
    LOOP, UNREACHABLE, _height, _signed_leb,
)
from crank_lang.backends.shared.wasm_binary import const, local_tee


_LOW_WORD = const(0xffffffff, 'i64')
_I32_MUL, _I64_MUL = 0x6c, 0x7e
# Integer add, multiply, and, or, xor. No floating-point reordering.
_COMMUTATIVE = (0x6a, 0x6c, 0x71, 0x72, 0x73, 0x7c, 0x7e, 0x83, 0x84, 0x85)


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


def _rotate(code, start, stop, slots, uses, edits):
    """Retain the zero-trip exit and test the updated index at the backedge."""
    if (not start or code[start - 1][2] != b'\x02\x40' or code[start][2] != b'\x03\x40'
            or stop + 1 >= len(code) or code[stop + 1][0] != END):
        return
    index, bound, compare, exit_ = code[start + 1:start + 5]
    tail = stop - 5
    # i64.ge_s / i64.ge_u at entry becomes i64.lt_s / i64.lt_u at the tail.
    if (index != code[tail] or bound[0] != LOCAL_GET or compare[0] not in (0x59, 0x5a)
            or exit_[:2] != [BR_IF, 1]):
        return
    # Unlike br 0, falling through the loop does not discard extra operands.
    # Unknown effects and additional branches also prevent rotation.
    if _height(code, start + 5, tail) != 0:
        return
    # Product reduction already owns both the projection span and each
    # product's operands, including reads of the original stride locals.
    reserved = {at for a, (b, _) in edits.items() for at in range(a, b)}
    saved = 0
    for at in range(start + 5, tail):
        if at in reserved:
            continue
        op, slot, _ = code[at]
        if op == LOCAL_GET and slot in slots and uses[slot] == 2:
            literal = slots[slot]
            if literal in reserved:
                continue  # Now a running product.
            edits[literal] = (literal + 2, [])
            edits[at] = (at + 1, [code[literal]])
            saved += 2
        elif (op == LOCAL_SET and at + 3 < tail and code[at + 1][0] == LOCAL_GET
              and code[at + 2][:2] == [LOCAL_GET, slot] and code[at + 3][0] in _COMMUTATIVE
              and reserved.isdisjoint(range(at, at + 4))):
            # Keep the written value under the next read, reversing the
            # two inputs of a commutative operation. No intervening writes.
            edits[at] = (at + 1, [[LOCAL_TEE, slot, local_tee(slot)]])
            edits[at + 2] = (at + 3, [])
            saved += 1
    if saved < 2:
        return  # Keep the static instruction count from growing.
    again = [BR_IF, 0, b'\x0d\x00']
    edits[start] = (start + 5, [index, bound, compare, again, code[start]])
    less = 0x53 if compare[0] == 0x59 else 0x54
    counter = index[1]
    edits[stop - 2] = (stop, [[LOCAL_TEE, counter, local_tee(counter)], bound,
                              [less, None, bytes((less,))], again])


def _loop(code, start, stop, uses, edits):
    # The only backedge increments the i64 counter by one. Allow exits
    # and trap guards, but no way to skip a product and reach that edge.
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
    for at in range(start + 1, tail):
        op, slot, _ = code[at]
        if op in (BLOCK, LOOP, BR, BR_TABLE) or (op == BR_IF and slot == 0):
            return
        if op == IF and (code[at + 1][0] != UNREACHABLE or code[at + 2][0] != END):
            return
        # Only the trap arm above has its own operand stack. A bare
        # unreachable makes the loop stack polymorphic, so a net height
        # of zero no longer proves the new fallthrough is balanced.
        if op == UNREACHABLE and code[at - 1][0] != IF:
            return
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

    changes = {}
    _replace_products(code, slots, products, projection, changes)
    _rotate(code, start, stop, slots, uses, changes)
    edits.update(changes)


def _replace_products(code, slots, products, projection, edits):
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
    """Only visit short, innermost loops. Preserve all trap guards."""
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
