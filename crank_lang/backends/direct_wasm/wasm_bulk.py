"""Copy and clear small values with loads and stores.

memory.copy and memory.fill are calls out of the compiled code in V8 at both
tiers, 5 to 10 ns each whatever the length, with every live register saved
around them. The emitter moves aggregates of a known size with them, most of
them slices, optionals and results of 16 or 24 bytes, for which a few loads
and stores take about 1 ns. The passes behind this one can also follow those
and remove them.

expand_small_bulk() replaces a copy or a zero fill of a small constant length.
What the operation does stays the same:
- A copy pushes every loaded value before the first store, so it reads the
  source as memory.copy does also where the two ranges overlap.
- A bulk operation checks its whole range before it writes. Every load comes
  before the stores, and the last bytes are stored first, so an access outside
  the memory traps, with the same trap, before anything is written.
- A length that is no sum of a few words ends in an access that overlaps the
  one before it. Alignment hints stay 1, since the operation asks for none.

Every access reads its address again. An operand that is a local, or a local
plus the offset of a field, which cannot wrap (see fold_offsets), is read where
the access is, provided that nothing wrote the local since the operand was
pushed. Any other operand goes to one of two i32 locals the function gets for
this, which nothing else reads.
"""
from itertools import repeat

from crank_lang.backends.shared.wasm_binary import OP, const, local_get, local_set, memory_op
from crank_lang.backends.direct_wasm.wasm_code import (BLOCK, CALL, END, IF, LOCAL_GET, LOCAL_SET, LOCAL_TEE, LOOP,
                                                       MEMORY_COPY, MEMORY_FILL, Unsupported, _remember,
                                                       _signed_leb, _small_const, _instructions, _structure)
from crank_lang.backends.direct_wasm.wasm_frame import _store_address

# Longest operation expanded where it runs repeatedly, and anywhere else. At 32
# bytes modules grow and programs gain nothing measurable; a limit of 16 for
# copies made log-summary 12% slower, since a Buffer takes 24. Up to 8 bytes the
# new code is about as short as the old.
MAX_BYTES, MAX_COLD_BYTES = 24, 8
_I32_CONST, _I32_ADD = 0x41, 0x6a
_BULK = OP['memory.copy'], OP['memory.fill']
_WORDS = ((8, 'i64.load', 'i64.store'), (4, 'i32.load', 'i32.store'),
          (2, 'i32.load16_u', 'i32.store16'), (1, 'i32.load8_u', 'i32.store8'))


def _accesses(size):
    """[(offset, width index)] of accesses that together cover size bytes, in ascending order."""
    found, at = [], 0
    while at < size:
        rest = size - at
        index = next(i for i, word in enumerate(_WORDS) if word[0] <= rest)
        wider = index - 1
        if at and rest > _WORDS[index][0] and wider >= 0 and _WORDS[wider][0] <= size:
            index, at = wider, size - _WORDS[wider][0]  # one access that overlaps the one before
        found.append((at, index))
        at += _WORDS[index][0]
    return found


def _operand(kept, end):
    """(first index, local, offset) of an operand ending before end that is a
    local or a local plus a small constant, or None."""
    if end >= 1 and kept[end - 1][0] == LOCAL_GET:
        return end - 1, kept[end - 1][1], 0
    if (end >= 3 and kept[end - 1][0] == _I32_ADD and kept[end - 2][0] == _I32_CONST
            and kept[end - 3][0] == LOCAL_GET):
        constant = _small_const(kept[end - 2][2])
        if constant is not None:
            return end - 3, kept[end - 3][1], constant
    return None


def _in_loops(instructions):
    """Per instruction, whether it stands inside a loop."""
    regions, loops, found = [], 0, []
    for op, _, _ in instructions:
        if op in (BLOCK, LOOP, IF):
            regions.append(op)
            loops += op == LOOP
        elif op == END and regions:
            loops -= regions.pop() == LOOP
        found.append(loops > 0)
    return found


def repeated_functions(functions, roots=()):
    """The indices in {index: wasm_inline.Function} that may run many times:
    roots, those called inside a loop or by themselves, and what any of these
    calls."""
    calls, work = {}, list(roots)
    for index, function in functions.items():
        try:
            instructions = function.decoded or _structure(function.code)
        except Unsupported:
            return set(functions)
        calls[index] = [item[1] for item in instructions if item[0] == CALL]
        if calls[index]:
            work += [callee for (op, callee, _), looped in zip(instructions, _in_loops(instructions))
                     if op == CALL and (looped or callee == index)]
    repeated = set()
    while work:
        index = work.pop()
        if index in calls and index not in repeated:
            repeated.add(index)
            work += calls[index]
    return repeated


def expand_small_bulk(code, first_local, repeated=True, arity=None):
    """(code, value types of the locals added from index first_local on).

    repeated says that the whole function may run many times, so that its
    operations outside loops are worth the bytes as well. arity gives (pops,
    pushes) of a call by function index."""
    if not any(op in code for op in _BULK):
        return code, ()
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code, ()
    kept, scratch, changed = [], 0, False

    def address(which):
        """(local, offset) of the operand that ends kept, taken off it."""
        nonlocal scratch
        found = _operand(kept, len(kept))
        if found is not None:
            del kept[found[0]:]
            return found[1:]
        at = _store_address(kept, len(kept), arity, need=1)
        found = _operand(kept, at + 1) if at >= 0 else None
        if found is not None and not any(item[0] in (LOCAL_SET, LOCAL_TEE) and item[1] == found[1]
                                         for item in kept[at + 1:]):
            # Pushed before other code ran, and still the same: read it here.
            del kept[found[0]:at + 1]
            return found[1:]
        if kept[-1][0] == LOCAL_TEE:
            local = kept.pop()[1]
        else:
            local, scratch = first_local + which, max(scratch, which + 1)
        kept.extend(_instructions(local_set(local)))
        return local, 0

    # Everything in a repeated function counts as inside a loop.
    for instruction, looped in zip(instructions, repeat(True) if repeated else _in_loops(instructions)):
        op = instruction[0]
        if op not in (MEMORY_COPY, MEMORY_FILL) or not kept or kept[-1][0] != _I32_CONST:
            kept.append(instruction)
            continue
        size = _signed_leb(kept[-1][2])
        if (not 0 < size <= (MAX_BYTES if looped else MAX_COLD_BYTES)
                or op == MEMORY_FILL and kept[-2][2] != b'\x41\x00'):
            kept.append(instruction)
            continue
        del kept[-1]
        accesses, new = _accesses(size), b''
        if op == MEMORY_FILL:
            del kept[-1]
            local, offset = address(0)
            for at, index in reversed(accesses):
                store = _WORDS[index][2]
                new += local_get(local) + const(0, store[:3]) + memory_op(store, offset=offset + at)
        else:
            source, source_offset = address(1)
            local, offset = address(0)
            for at, index in accesses:
                new += (local_get(local) + local_get(source)
                        + memory_op(_WORDS[index][1], offset=source_offset + at))
            for at, index in reversed(accesses):
                new += memory_op(_WORDS[index][2], offset=offset + at)
        kept.extend(_instructions(new))
        changed = True
    if not changed:
        return code, ()
    code = b''.join([item[2] for item in kept])
    _remember(code, kept)
    return code, ('i32',) * scratch
