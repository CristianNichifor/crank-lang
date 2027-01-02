"""Temporaries the emitter and the dropped checks leave in a function body.

A check needs its operands twice, so the emitter keeps an index and the base
it indexes in locals. drop_decided_checks() removes a check that cannot fail
and leaves those locals behind: written once, read once, a few instructions
on. Four rewrites remove them. None adds an instruction, moves a store, a
call or a trap, or changes what a load reads:

forward_temporaries()     a value written to a local once and read once, later
                          in the same straight line, is computed where it is
                          read; the local goes.
narrow_extended_locals()  an i64 local that only ever holds a widened i32 and
                          is only read to be wrapped again holds the i32.
                          A preserved high half that stays zero needs no mask.
join_temporaries()        a temporary whose last use is a copy is written to the
                          copy's local at once, and the test of a checked sum
                          reads the operand that is at hand.
float_offsets()           `base; i32.const c; i32.add; offset; i32.add` as the
                          address of a load or store gives c to the memarg.

They run on a module without debug data only: instructions move, so line
marks, trap sites and DWARF locations would no longer hold. Code decode()
declines is returned unchanged.
"""
from collections import Counter

from crank_lang.backends.shared.wasm_binary import const
from crank_lang.backends.direct_wasm import wasm_code
from crank_lang.backends.direct_wasm.wasm_code import (BLOCK, BR, BR_IF, BR_TABLE, CALL, ELSE, END, FOLD_LIMIT,
                                                       GLOBAL_GET, GLOBAL_SET, IF, LOCAL_GET, LOCAL_SET, LOCAL_TEE,
                                                       LOOP, RETURN, UNREACHABLE, Unsupported, _encode_u32, _leb,
                                                       _instructions, _remember, _small_const, _stack_effect)

_CONTROL = frozenset((BLOCK, LOOP, IF, ELSE, END, BR, BR_IF, BR_TABLE, RETURN, UNREACHABLE))
_CALL_INDIRECT, _MEMORY_GROW = 0x11, 0x40
_I32_CONST, _I32_ADD = 0x41, 0x6a
_WRAP, _EXTEND_S, _EXTEND_U = 0xa7, 0xac, 0xad
_I64_AND, _I64_OR, _HIGH_HALF = 0x83, 0x84, const(-1 << 32, 'i64')
_NONE = (None, None)
_WRITE, _READ, _SUM = range(3)  # the plans of join_temporaries
# Unsigned less-than and the sum whose overflow it tests.
_SUM_TESTS = {0x49: _I32_ADD, 0x54: 0x7c}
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
    if LOCAL_SET not in code or LOCAL_GET not in code:
        return code
    try:
        instructions = _instructions(code)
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


def _keeps_high_half(instructions, at, local):
    """Whether the read of local at at only carries its upper half into the widened i32 written back to it."""
    return (1 <= at < len(instructions) - 4 and instructions[at][0] == LOCAL_GET and instructions[at][1] == local
            and instructions[at + 1][2] == _HIGH_HALF and instructions[at + 2][0] == _I64_AND
            and instructions[at + 3][0] == _I64_OR and instructions[at + 4][0] == LOCAL_SET
            and instructions[at + 4][1] == local and instructions[at - 1][0] == _EXTEND_U)


def narrow_extended_locals(code, params, locals_):
    """(code, locals) with each i64 local that only holds a widened i32 kept as that i32.

    Such a local is declared by the function, every write of it directly
    follows an i64.extend_i32_u, or every one an i64.extend_i32_s, and every
    read is directly followed by i32.wrap_i64. Wrapping a widened value gives
    the value back, so the widening and the wraps go: a new i32 local takes the
    writes, and a local.tee leaves the widening behind it for the value that
    stays on the stack. A local never written reads as zero in both types.

    A frame cell that holds the address of a slice keeps the upper half of its
    word: `address; i64.extend_i32_u; local.get L; HIGH_HALF; i64.and; i64.or;
    local.set L`. L starts at zero. If each write zero-extends or preserves
    its upper half this way, the upper half stays zero even around a loop.
    The four instructions preserving it can go even when a full-width read
    requires keeping L as i64."""
    if _EXTEND_U not in code and _EXTEND_S not in code:
        return code, locals_
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code, locals_
    count = len(instructions)
    extended, refused, wide_reads, masked = {}, set(), set(), set()
    for at, (op, local, _) in enumerate(instructions):
        if not LOCAL_GET <= op <= LOCAL_TEE or local < params or local in refused:
            continue
        if locals_[local - params] != 'i64':
            refused.add(local)
        elif op == LOCAL_GET:
            if at + 1 == count or instructions[at + 1][0] != _WRAP and not _keeps_high_half(instructions, at, local):
                wide_reads.add(local)
        else:
            before = instructions[at - 1][0] if at else None
            if before == _I64_OR and at > 4 and _keeps_high_half(instructions, at - 4, local):
                masked.add(local)
                before = _EXTEND_U
            if before not in (_EXTEND_S, _EXTEND_U) or extended.setdefault(local, before) != before:
                refused.add(local)
    eligible = set(extended) - refused
    chosen = {local: params + len(locals_) + index
              for index, local in enumerate(sorted(eligible - wide_reads))}
    unmask = eligible & masked & wide_reads
    if not chosen and not unmask:
        return code, locals_
    out, skip = [], 0
    for at, item in enumerate(instructions):
        if skip:
            skip -= 1
            continue
        op, local, _ = item
        if op == LOCAL_GET and local in unmask and _keeps_high_half(instructions, at, local):
            skip = 3  # keep the unsigned widening and the original i64 write
            continue
        if LOCAL_GET <= op <= LOCAL_TEE and local in chosen:
            renamed = [op, chosen[local], bytes((op,)) + _encode_u32(chosen[local])]
            if op == LOCAL_GET and instructions[at + 1][0] != _WRAP:
                skip = 3  # the upper half: the write follows its widening
            elif op == LOCAL_GET:
                out.append(renamed)
                skip = 1  # the wrap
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


def join_temporaries(code):
    """code without the moves between locals that only hand a value on.

    A straight line ends at every control instruction but a plain trap guard,
    which falls through or ends the run. A local is a temporary when a write
    in the same straight line precedes each of its reads. No path takes its
    value elsewhere, so behind its last read in front of a write or of the end
    of the line it is dead, and:
    - `V; local.set T; ...; local.get T; local.set L`, with T dead behind the
      copy and L not used from the write of T on, writes L at once. The reads of
      T in between read L, and the copy goes.
    - `local.get S; local.set T; ...; local.get T`, with no write of S in front
      of the last read of T, reads S, and the copy goes.
    - `A; B; local.set R; local.tee T; local.get R; add; local.tee S; local.get
      T; lt_u`, with T dead behind it, becomes `A; B; local.tee R; add;
      local.tee S; local.get R; lt_u`: an unsigned sum wraps exactly when it is
      below one operand, and exactly when it is below the other. With a
      constant for R the test reads the constant, and T goes. Without the write
      of T the test reads the second operand too, which often lets S be T.
    - `local.tee T` of a temporary that nothing reads goes.
    Only locals change: no other instruction is added, removed or moved."""
    # Every join either uses a tee or copies a read to a local.
    if LOCAL_TEE not in code and (LOCAL_SET not in code or LOCAL_GET not in code):
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    # Collect carried reads across all lines. Only a tee or a local copy
    # can trigger a join, so skip the second walk of lines without either.
    written, carried, lines, guarded, count = set(), set(), [], 0, len(instructions)
    start, candidate = 0, False
    for at, (op, local, raw) in enumerate(instructions):
        if op > LOCAL_TEE:
            continue
        if op == LOCAL_GET:
            if local not in written:
                carried.add(local)
        elif op > LOCAL_GET:
            written.add(local)
            if op == LOCAL_TEE or (at > start and instructions[at - 1][0] == LOCAL_GET):
                candidate = True
        elif op <= RETURN and at >= guarded:
            if (op == IF and at + 2 < count and instructions[at + 1][0] == UNREACHABLE and raw == b'\x04\x40'
                    and instructions[at + 2][0] == END):
                guarded = at + 3
            else:
                if candidate and at - start > 2:
                    lines.append((start, at))
                start, candidate = at + 1, False
                written.clear()
    if candidate and count - start > 2:
        lines.append((start, count))
    if not lines:
        return code
    # Only a join needs a private mutable list. The rows are still cached.
    instructions = wasm_code._copy_rows(instructions)
    dropped, changed = set(), False
    for start, stop in lines:
        changed |= _join_line(instructions, start, stop, carried, dropped)
    if not dropped and not changed:
        return code
    if dropped:
        instructions = [item for at, item in enumerate(instructions) if at not in dropped]
    joined = b''.join([item[2] for item in instructions])
    _remember(joined, instructions)
    return joined


def _rename(instructions, at, local):
    op = instructions[at][0]
    instructions[at] = [op, local, bytes((op,)) + _encode_u32(local)]


def _apply(instructions, dropped, plan):
    """Carry out what join_temporaries planned for a temporary that turned out dead."""
    kind, at, target, uses = plan
    if kind == _SUM:
        # at: the unsigned less-than behind the sum.
        if instructions[at - 4][0] == LOCAL_GET:
            dropped.update((at - 6, at - 4))
            _rename(instructions, at - 5, target)
            _rename(instructions, at - 1, target)
        else:
            dropped.add(at - 5)
            instructions[at - 1] = instructions[at - 4]
        return
    for use in uses:
        _rename(instructions, use, target)
    if kind == _READ:
        # at: the write of the copy.
        dropped.add(at)
        if instructions[at][0] == LOCAL_SET: dropped.add(at - 1)
        return
    # at: the read of the copy.
    dropped.add(at)
    op, _, raw = instructions[at + 1]
    if op == LOCAL_SET: dropped.add(at + 1)
    else: instructions[at + 1] = [LOCAL_GET, target, bytes((LOCAL_GET,)) + raw[1:]]


def _join_line(instructions, start, stop, carried, dropped):
    """Join the temporaries of one straight line; whether a sum test reads its other operand now.

    used: where each local was last read or written, planned reads included.
    uses: the write of a temporary and its reads. A local is in it only while
    no plan touches that write. plans: what to do with a local once it is dead.
    copies: a temporary that holds what another local holds, as a plan; its
    source becomes None when that is written, and then no read may follow."""
    used, uses, plans, copies, changed = {}, {}, {}, {}, False
    for at in range(start, stop):
        op, local, _ = instructions[at]
        if op > LOCAL_TEE and op not in _SUM_TESTS:
            continue
        if op == LOCAL_GET:
            if local in plans: del plans[local]
            used[local] = at
            known = uses.get(local)
            if known is not None:
                following = instructions[at + 1] if at + 1 < stop else _NONE
                if ((following[0] == LOCAL_SET or following[0] == LOCAL_TEE) and following[1] != local
                        and used.get(following[1], -1) < known[0]):
                    plans[local] = _WRITE, at, following[1], known
                    del uses[local]
                else:
                    known.append(at)
            elif local in copies:
                copy = copies[local]
                if copy[0]:
                    copy[3].append(at)
                    used[copy[2]] = at
                else:
                    del copies[local]
        elif op == LOCAL_SET or op == LOCAL_TEE:
            if local in plans: _apply(instructions, dropped, plans.pop(local))
            if local in copies: _apply(instructions, dropped, (_READ, *copies.pop(local)[1:]))
            for copy in copies.values():
                if copy[2] == local: copy[0] = False
            used[local] = at
            known = uses.pop(local, None)
            if known is not None and len(known) == 1 and instructions[known[0]][0] == LOCAL_TEE:
                dropped.add(known[0])
            if local in carried:
                continue
            if at > start and instructions[at - 1][0] == LOCAL_GET and instructions[at - 1][1] != local:
                source = instructions[at - 1][1]
                plan = plans.get(source)
                if (plan is None or plan[1] != at - 1) and source not in copies:
                    uses.pop(source, None)
                    copies[local] = [True, at, source, []]
            else:
                uses[local] = [at]
        elif op > LOCAL_TEE and at - start >= 5:
            first, second, add, total, test = instructions[at - 5:at]
            kept, other = test[1], second[1]
            if (test[0] != LOCAL_GET or total[0] != LOCAL_TEE or add[0] != _SUM_TESTS[op] or total[1] == kept
                    or first[1] != kept or other == kept):
                continue
            constant = 0x41 <= second[0] <= 0x42
            if not constant and (second[0] != LOCAL_GET or other == total[1]):
                continue
            if first[0] == LOCAL_GET:
                if constant and len(second[2]) > 2:
                    continue
                # Read the second operand in the test, so that kept may be written by the sum.
                instructions[at - 1] = second
                changed = True
                used[kept] = at - 5
                for reads in (uses.get(kept), copies[kept][3] if kept in copies else None):
                    if reads: reads.remove(at - 1)
                if not constant:
                    used[other] = at - 1
                    if other in uses: uses[other].append(at - 1)
                    elif other in copies:
                        copy = copies[other]
                        if copy[0]:
                            copy[3].append(at - 1)
                            used[copy[2]] = at - 1
                        else:
                            del copies[other]  # the sum went to its source
            elif first[0] == LOCAL_TEE and uses.get(kept, _NONE)[0] == at - 5:
                if constant:
                    if len(second[2]) > 4: continue  # more bytes than the local takes
                elif uses.get(other, _NONE)[0] == at - 6 and instructions[at - 6][0] == LOCAL_SET:
                    del uses[other]
                    used[other] = at - 1
                else:
                    continue
                del uses[kept]
                plans[kept] = _SUM, at, other, None
    for plan in plans.values():
        _apply(instructions, dropped, plan)
    for copy in copies.values():
        _apply(instructions, dropped, (_READ, *copy[1:]))
    for known in uses.values():
        if len(known) == 1 and instructions[known[0]][0] == LOCAL_TEE: dropped.add(known[0])
    return changed


def float_offsets(code):
    """code with a constant inside the address of a load or store moved to its memarg.

    The emitter adds an element's offset to the address of the array that
    holds it: `base; i32.const c; i32.add; offset; i32.add`. The sum is the
    address of an element, so base + offset is an address inside the same
    object and adding c to it cannot wrap either (see fold_offsets). Nothing
    is reordered: base and offset are computed as before, c is not added."""
    # The field constant and both additions must be present before the
    # first edit. The variable offset can span many instructions.
    if _I32_CONST not in code or code.count(_I32_ADD) < 2:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    # The address walk only looks backwards. Use the borrowed input
    # until an offset actually moves, then follow the edited prefix.
    kept = instructions
    for at, instruction in enumerate(instructions):
        op, _, raw = instruction
        if kept is not instructions:
            kept.append(instruction)
        if not 0x28 <= op <= 0x3e:
            continue
        # The instruction that leaves the address: below the value of a store.
        end = at if kept is instructions else len(kept) - 1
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
        if kept is instructions:
            kept = list(instructions[:at + 1])
        del kept[start - 2:start]
        kept[-1] = [op, None, raw[:position] + _encode_u32(offset + constant)]
    if kept is instructions:
        return code
    floated = b''.join([item[2] for item in kept])
    _remember(floated, kept)
    return floated
