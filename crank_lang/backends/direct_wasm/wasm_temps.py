"""Temporaries the emitter and the dropped checks leave in a function body.

A check needs its operands twice, so the emitter keeps an index and the base
it indexes in locals. drop_decided_checks() removes a check that cannot fail
and leaves those locals behind: written once, read once, a few instructions
on. Three rewrites remove them. None adds an instruction, moves a store, a
call or a trap, or changes what a load reads:

forward_temporaries()     a value written to a local once and read once, later
                          in the same straight line, is computed where it is
                          read; the local goes.
narrow_extended_locals()  an i64 local that only ever holds a widened i32 and
                          is only read to be wrapped again holds the i32.
float_offsets()           `base; i32.const c; i32.add; offset; i32.add` as the
                          address of a load or store gives c to the memarg.

They run on a module without debug data only: instructions move, so line
marks, trap sites and DWARF locations would no longer hold. Code decode()
declines is returned unchanged.
"""
from collections import Counter

from crank_lang.backends.direct_wasm.wasm_code import (BLOCK, BR, BR_IF, BR_TABLE, CALL, ELSE, END, FOLD_LIMIT,
                                                       GLOBAL_GET, GLOBAL_SET, IF, LOCAL_GET, LOCAL_SET, LOCAL_TEE,
                                                       LOOP, RETURN, UNREACHABLE, Unsupported, _encode_u32, _leb,
                                                       _remember, _small_const, _stack_effect, decode)

_CONTROL = frozenset((BLOCK, LOOP, IF, ELSE, END, BR, BR_IF, BR_TABLE, RETURN, UNREACHABLE))
_CALL_INDIRECT, _MEMORY_GROW = 0x11, 0x40
_I32_CONST, _I32_ADD = 0x41, 0x6a
_WRAP, _EXTEND_S, _EXTEND_U = 0xa7, 0xac, 0xad
# Integer division and remainder trap on zero, and the plain float to integer
# conversions on a value out of range: a temporary that holds one stays.
_TRAPPING = frozenset((0x6d, 0x6e, 0x6f, 0x70, 0x7f, 0x80, 0x81, 0x82, *range(0xa8, 0xac), *range(0xae, 0xb2)))


def _movable(op):
    """0 for an instruction with no effect that reads only locals and its
    operands, 1 for one that also reads memory or a global, None otherwise."""
    if op == LOCAL_GET or 0x41 <= op <= 0x44:
        return 0
    if op == GLOBAL_GET or 0x28 <= op <= 0x35:
        return 1
    if 0x45 <= op <= 0xc4 and op not in _TRAPPING:
        return 0
    return None


def _value_start(out, end):
    """Index in out of the first instruction of the straight-line sequence
    that ends before `end` and leaves exactly one value, or None."""
    at, need = end - 1, 1
    while need:
        if at < 0:
            return None
        effect = _stack_effect(out[at][0])
        if effect is None or effect[1] > need:
            return None
        need += effect[0] - effect[1]
        at -= 1
    return at + 1


def forward_temporaries(code):
    """code with each single-use temporary computed where it is read.

    A temporary is a local with one write, a local.set, and one read. Its
    value moves to the read when the read follows in the same straight line
    (no block, loop, if, branch or end between them, so the read runs exactly
    when the write did), the value is computed without effect and cannot trap,
    and nothing between the two writes a local it reads. A value that reads
    memory or a global moves only past instructions that write neither and
    cannot trap: no store, call, bulk memory instruction, global.set, division
    or trap guard stands between. A value that reads only locals also moves
    past a plain trap guard, which either falls through or ends the run.

    The value is held back when its write is seen and put down again, with
    the write, in front of the first instruction that stops the move."""
    try:
        instructions = decode(code)
    except Unsupported:
        return code
    reads = Counter([local for op, local, _ in instructions if op == LOCAL_GET])
    writes = Counter([local for op, local, _ in instructions if op == LOCAL_SET or op == LOCAL_TEE])
    single = {local for local, count in reads.items() if count == 1 and writes[local] == 1}
    if not single:
        return code
    # Where the one read of each stands: a write behind its read is left alone.
    read_at = {local: at for at, (op, local, _) in enumerate(instructions) if op == LOCAL_GET and local in single}
    out, changed = [], False
    # local: (its value's instructions, the locals they read, reads memory, its write)
    held = {}

    def settle(stops):
        """Put back, in the order they were written, the held values `stops` names."""
        for local in [local for local in held if stops(held[local])]:
            value, _, _, write = held.pop(local)
            out.extend(value)
            out.append(write)

    index, count = 0, len(instructions)
    while index < count:
        item = instructions[index]
        op, immediate, raw = item
        index += 1
        if op == LOCAL_GET:
            entry = held.pop(immediate, None)
            if entry is None:
                out.append(item)
            else:
                out.extend(entry[0])
                changed = True
            continue
        if op == LOCAL_SET and immediate in single and read_at[immediate] >= index:
            start = _value_start(out, len(out))
            if start is not None:
                value = out[start:]
                kinds = [_movable(part[0]) for part in value]
                if None not in kinds:
                    del out[start:]
                    if held:
                        settle(lambda entry: immediate in entry[1])
                    held[immediate] = (value, frozenset([part[1] for part in value if part[0] == LOCAL_GET]),
                                       1 in kinds, item)
                    continue
        if held:
            if (op == IF and raw == b'\x04\x40' and index + 1 < count and instructions[index][0] == UNREACHABLE
                    and instructions[index + 1][0] == END):
                # A plain trap guard: it falls through or the run ends. A
                # value that reads memory stays in front of it all the same,
                # so that a load never moves behind a trap.
                settle(lambda entry: entry[2])
                out += instructions[index - 1:index + 2]
                index += 2
                continue
            if op in _CONTROL:
                settle(lambda entry: True)
            elif op == LOCAL_SET or op == LOCAL_TEE:
                settle(lambda entry: immediate in entry[1])
            elif (0x36 <= op <= 0x3e or op == CALL or op == _CALL_INDIRECT or op == GLOBAL_SET or op == _MEMORY_GROW
                  or op in _TRAPPING or op > 0xff):
                settle(lambda entry: entry[2])
        out.append(item)
    if held:
        settle(lambda entry: True)
    if not changed:
        return code
    forwarded = b''.join([part[2] for part in out])
    _remember(forwarded, out)
    return forwarded


def narrow_extended_locals(code, params, locals_):
    """(code, locals) with each i64 local that only holds a widened i32 kept as that i32.

    Such a local is declared by the function, every write of it directly
    follows an i64.extend_i32_u, or every one an i64.extend_i32_s, and every
    read is directly followed by i32.wrap_i64. Wrapping a widened value gives
    the value back, so the widening and the wraps go: a new i32 local takes the
    writes, and a local.tee leaves the widening behind it for the value that
    stays on the stack. A local never written reads as zero in both types."""
    try:
        instructions = decode(code)
    except Unsupported:
        return code, locals_
    count = len(instructions)
    extended, refused = {}, set()
    for at, (op, local, _) in enumerate(instructions):
        if not LOCAL_GET <= op <= LOCAL_TEE or local < params or local in refused:
            continue
        if locals_[local - params] != 'i64':
            refused.add(local)
        elif op == LOCAL_GET:
            if at + 1 == count or instructions[at + 1][0] != _WRAP:
                refused.add(local)
        else:
            before = instructions[at - 1][0] if at else None
            if before not in (_EXTEND_S, _EXTEND_U) or extended.setdefault(local, before) != before:
                refused.add(local)
    chosen = {local: params + len(locals_) + index
              for index, local in enumerate(sorted(set(extended) - refused))}
    if not chosen:
        return code, locals_
    out, skip = [], False
    for at, item in enumerate(instructions):
        if skip:
            skip = False
            continue
        op, local, _ = item
        if LOCAL_GET <= op <= LOCAL_TEE and local in chosen:
            renamed = [op, chosen[local], bytes((op,)) + _encode_u32(chosen[local])]
            if op == LOCAL_GET:
                out.append(renamed)
                skip = True  # the wrap
            else:
                widening = out.pop()
                out.append(renamed)
                if op == LOCAL_TEE:
                    out.append(widening)
            continue
        out.append(item)
    narrowed = b''.join([part[2] for part in out])
    _remember(narrowed, out)
    return narrowed, tuple(locals_) + ('i32',) * len(chosen)


def float_offsets(code):
    """code with a constant inside the address of a load or store moved to its memarg.

    The emitter adds an element's offset to the address of the array that
    holds it: `base; i32.const c; i32.add; offset; i32.add`. The sum is the
    address of an element, so base + offset is an address inside the same
    object and adding c to it cannot wrap either (see fold_offsets). Nothing
    is reordered: base and offset are computed as before, c is not added."""
    try:
        instructions = decode(code)
    except Unsupported:
        return code
    kept, changed = [], False
    for instruction in instructions:
        op, _, raw = instruction
        kept.append(instruction)
        if not 0x28 <= op <= 0x3e:
            continue
        # The instruction that leaves the address: below the value of a store.
        end = len(kept) - 1
        if op >= 0x36:
            end = _value_start(kept, end)
            if end is None:
                continue
        if end < 1 or kept[end - 1][0] != _I32_ADD:
            continue
        start = _value_start(kept, end - 1)
        if start is None or start < 2 or kept[start - 1][0] != _I32_ADD or kept[start - 2][0] != _I32_CONST:
            continue
        flags, position = _leb(raw, 1)
        if flags & 0x40:
            continue
        offset, _ = _leb(raw, position)
        constant = _small_const(kept[start - 2][2])
        if constant is None or offset + constant >= FOLD_LIMIT * 64:
            continue
        del kept[start - 2:start]
        kept[-1] = [op, None, raw[:position] + _encode_u32(offset + constant)]
        changed = True
    if not changed:
        return code
    floated = b''.join([item[2] for item in kept])
    _remember(floated, kept)
    return floated
