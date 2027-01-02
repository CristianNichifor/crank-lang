"""Decode emitted Wasm function code into instructions.

decode() covers the core instructions the Direct emitter and Clang produce.
Anything else (SIMD, GC, exceptions) raises Unsupported, so a caller that
rewrites code can leave the function unchanged instead of guessing.
"""


class Unsupported(ValueError):
    pass


BLOCK, LOOP, IF, ELSE, END = 0x02, 0x03, 0x04, 0x05, 0x0b
UNREACHABLE, BR, BR_IF, BR_TABLE, RETURN, CALL = 0x00, 0x0c, 0x0d, 0x0e, 0x0f, 0x10
LOCAL_GET, LOCAL_SET, LOCAL_TEE, GLOBAL_GET, GLOBAL_SET = 0x20, 0x21, 0x22, 0x23, 0x24
MEMORY_COPY, MEMORY_FILL = 0xfc0a, 0xfc0b
_BARE = frozenset((0x00, 0x01, 0x05, 0x0b, 0x0f, 0x1a, 0x1b))
_INDEXED = frozenset((0x0c, 0x0d, 0x10, 0x20, 0x21, 0x22, 0x23, 0x24))
_BLOCKTYPES = frozenset((0x40, 0x7f, 0x7e, 0x7d, 0x7c))


def _leb(code, position):
    value = shift = 0
    while True:
        byte = code[position]
        position += 1
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value, position
        shift += 7
        if shift > 63:
            raise Unsupported('Overlong LEB128')


# The passes over a function's code each decode it, and most return it
# unchanged, so the next pass would decode the same bytes again.
_DECODED = {}
# Mutable lists can also be requested after a pass has inspected the
# shared rows. Keep both paths visible to the compiler work profiler.
_copy_rows = list


def decode(code):
    """Return [opcode, immediate, raw bytes] per instruction: a new list each
    call, whose items callers share and must replace, never change."""
    return _copy_rows(_instructions(code))


def _instructions(code):
    """Borrow the cached tuple for a read-only pass. Its rows are shared too."""
    cached = _scalar(bytes(code))
    if isinstance(cached, str):
        raise Unsupported(cached)
    return cached


def _scalar(code):
    """Cache scalar rows or the reason this body must skip scalar passes.

    A vector or worker atomic can follow a long scalar prefix. Retain the
    rejection text alone so later passes need neither that walk nor a saved
    traceback. Structural decodes never enter this cache.
    """
    cached = _DECODED.get(code)
    if cached is None:
        try:
            cached = tuple(_decode(code))
        except Unsupported as error:
            cached = str(error)
        if len(_DECODED) >= 8:
            _DECODED.pop(next(iter(_DECODED)))
        _DECODED[code] = cached
    return cached


def _remember(code, instructions):
    """Record the instructions of code that a pass has just built from decoded
    items, so the next pass does not decode those bytes again.

    Each item must be what _decode() returns for its own raw bytes; code is
    their raw bytes joined, which decode to the same items in the same order
    because an instruction's length is fixed by its own leading bytes."""
    if len(_DECODED) >= 8 and code not in _DECODED:
        _DECODED.pop(next(iter(_DECODED)))
    _DECODED[code] = tuple(instructions)


def _spliced(code, instructions, kept, start):
    """The code of kept followed by instructions[start:], recorded for the next
    pass. start is 0 when the pass replaced nothing, and code is returned."""
    if not start:
        return code
    kept.extend(instructions[start:])
    rewritten = b''.join([item[2] for item in kept])
    _remember(rewritten, kept)
    return rewritten


def decode_structure(code):
    """Walk calls and source locations across Direct SIMD and worker atomics.

    Scalar optimizers continue to use decode() and decline such bodies. Never
    cache these instructions or infer scalar stack effects for them.
    """
    rows = _structure(code)
    return rows if isinstance(rows, list) else list(rows)


def _structure(code):
    """Read-only structural walk, borrowing scalar rows when available."""
    code = bytes(code)
    cached = _scalar(code)
    if isinstance(cached, str):
        return _decode(code, structural=True)
    return cached


# Only the subset emitted by direct_wasm_memory. The lane immediate is one
# byte even when the subopcode occupies multiple bytes.
_VECTOR_LANES = (16, 16, 16, 8, 8, 8, 4, 4, 2, 2, 4, 4, 2, 2)
_VECTOR_BARE = frozenset((0x0f, 0x10, 0x11, 0x12, 0x13, 0x14,  # splat
                          0x24, 0x2e, 0x38, 0xd7, 0x42, 0x48,  # ne
                          0x23, 0x25, 0x26, 0x29, 0x2a, 0x64,  # i8x16 eq, lt, le, bitmask
                          0x2d, 0x2f, 0x30, 0x33, 0x34, 0x84,  # i16x8
                          0x37, 0x39, 0x3a, 0x3d, 0x3e, 0xa4,  # i32x4
                          0xd6, 0xd8, 0xda, 0xc4,              # i64x2
                          0x41, 0x43, 0x45, 0x47, 0x49, 0x4b,  # f32x4 and f64x2 eq, lt, le
                          0x4e, 0x50, 0x51, 0x52,              # and, or, xor, bitselect
                          0x53, 0x6e, 0x8e, 0xae, 0xce,        # any_true, integer add
                          0x6f, 0x70, 0x72, 0x73, 0x8f, 0x90, 0x92, 0x93,  # saturating add/sub
                          0x71, 0x91, 0xb1, 0xd1,              # integer sub
                          0x95, 0xb5, 0xd5, 0x9e, 0x9f,        # integer mul, extmul
                          0xe0, *range(0xe3, 0xeb),            # f32x4 abs, sqrt through pmin
                          0xec, *range(0xef, 0xf7)))           # f64x2 counterparts


def _vector_u32(code, position):
    value, end = _leb(code, position)
    if end - position > 5 or value > 0xffffffff:
        raise Unsupported('Invalid SIMD u32 operand')
    return value, end


def _vector(code, position):
    sub, position = _vector_u32(code, position)
    if sub in (0x00, 0x09, 0x0b):  # v128.load, load32_splat and store
        alignment, position = _vector_u32(code, position)
        _, position = _vector_u32(code, position)
        if alignment > (2 if sub == 0x09 else 4):
            raise Unsupported('Invalid SIMD memory operand')
    elif sub == 0x0c:  # v128.const has 16 uninterpreted bytes
        if position + 16 > len(code):
            raise Unsupported('Truncated SIMD constant')
        position += 16
    elif sub == 0x0d:  # i8x16.shuffle consumes sixteen lane indices
        lanes = code[position:position + 16]
        if len(lanes) != 16 or any(lane >= 32 for lane in lanes):
            raise Unsupported('Invalid SIMD shuffle lanes')
        position += 16
    elif 0x15 <= sub <= 0x22:
        if code[position] >= _VECTOR_LANES[sub - 0x15]:
            raise Unsupported('Invalid SIMD lane')
        position += 1
    elif sub not in _VECTOR_BARE:
        raise Unsupported(f'Unsupported 0xfd instruction {sub}')
    return 0xfd00 | sub, position


def _fixed_rows():
    """The rows of the instructions whose bytes fix the whole row.

    one[op] is the row of an instruction without immediates. two[op][byte] is
    the row of an instruction whose only immediate is one LEB byte below 0x80:
    an index, an i32 or i64 constant, or a block type. Both tables have 256
    entries and never grow. Their rows are shared by every decoded function,
    under decode()'s rule that a row is replaced and never changed.
    """
    one, two = [None] * 256, [None] * 256
    for op in (*range(0x45, 0xc5), *_BARE):
        one[op] = [op, None, bytes((op,))]
    for op in _INDEXED:
        two[op] = tuple([op, byte, bytes((op, byte))] for byte in range(0x80))
    for op in (0x41, 0x42):
        two[op] = tuple([op, None, bytes((op, byte))] for byte in range(0x80))
    for op in (BLOCK, LOOP, IF):
        # Any other single byte is a type index, which has no immediate.
        two[op] = tuple([op, byte if byte in _BLOCKTYPES else None, bytes((op, byte))]
                        for byte in range(0x80))
    return tuple(one), tuple(two)


_ONE_BYTE_ROWS, _TWO_BYTE_ROWS = _fixed_rows()


def _decode(code, structural=False):
    """Return [opcode, immediate, raw bytes] per instruction.

    Prefixed opcodes are reported as (prefix << 8) | subopcode. The immediate is
    the index of local, global, call and branch instructions, the block type
    byte of block/loop/if (None for a type index), and None otherwise.
    """
    result, position, size = [], 0, len(code)
    append, one_byte, two_byte = result.append, _ONE_BYTE_ROWS, _TWO_BYTE_ROWS
    try:
        while position < size:
            op = code[position]
            row = one_byte[op]
            if row is not None:
                position += 1
                append(row)
                continue
            rows = two_byte[op]
            if rows is not None:
                # A missing byte is the same truncation the long forms report.
                immediate = code[position + 1]
                if immediate < 0x80:
                    position += 2
                    append(rows[immediate])
                    continue
            start = position
            position += 1
            immediate = None
            if op in _INDEXED:
                # Most immediates are one LEB byte: read those without a call.
                immediate = code[position]
                if immediate < 0x80:
                    position += 1
                else:
                    immediate, position = _leb(code, position)
            elif 0x28 <= op <= 0x3e:
                flags = code[position]
                if flags < 0x80:
                    position += 1
                else:
                    flags, position = _leb(code, position)
                if flags & 0x40:
                    _, position = _leb(code, position)
                if code[position] < 0x80:
                    position += 1
                else:
                    _, position = _leb(code, position)
            elif op == 0x41 or op == 0x42:
                if code[position] < 0x80:
                    position += 1
                else:
                    _, position = _leb(code, position)
            elif op == BLOCK or op == LOOP or op == IF:
                if code[position] in _BLOCKTYPES:
                    immediate = code[position]
                    position += 1
                else:
                    _, position = _leb(code, position)
            elif op == 0x43:
                position += 4
            elif op == 0x44:
                position += 8
            elif op == 0x3f or op == 0x40:
                position += 1
            elif op == BR_TABLE:
                count, position = _leb(code, position)
                for _ in range(count + 1):
                    _, position = _leb(code, position)
            elif op == 0x11:
                _, position = _leb(code, position)
                _, position = _leb(code, position)
            elif op == 0x1c:
                count, position = _leb(code, position)
                position += count
            elif op == 0xfd and structural:
                op, position = _vector(code, position)
            elif op == 0xfe and structural:
                # Private worker notify/wait32 and full-width integer or
                # packed load/store/add/exchange/compare-exchange. Every
                # memarg has natural alignment and zero displacement.
                sub = code[position]
                if sub in (0x00, 0x01, 0x10, 0x17, 0x1e, 0x41, 0x48):
                    memarg = b'\x02\x00'
                elif sub in (0x11, 0x18, 0x1f, 0x42, 0x49):
                    memarg = b'\x03\x00'
                elif sub in (0x12, 0x19, 0x20, 0x43, 0x4a):
                    memarg = b'\x00\x00'
                elif sub in (0x13, 0x1a, 0x21, 0x44, 0x4b):
                    memarg = b'\x01\x00'
                else:
                    raise Unsupported('Unsupported worker atomic instruction')
                if code[position + 1:position + 3] != memarg:
                    raise Unsupported('Unsupported worker atomic instruction')
                op, position = 0xfe00 | sub, position + 3
            elif op == 0xfc:
                sub, position = _leb(code, position)
                op = 0xfc00 | sub
                if sub == 8:
                    _, position = _leb(code, position)
                    position += 1
                elif sub == 10:
                    position += 2
                elif sub == 11:
                    position += 1
                elif sub > 7:
                    raise Unsupported(f'Unsupported 0xfc instruction {sub}')
            else:
                raise Unsupported(f'Unsupported Wasm opcode 0x{op:02x}')
            append([op, immediate, code[start:position]])
    except IndexError:
        raise Unsupported('Truncated Wasm code') from None
    if position != size:
        raise Unsupported('Truncated Wasm code')
    return result


def tee_pairs(code):
    """code with each local.set immediately followed by local.get of the same
    local merged into one local.tee. No branch can land between the two."""
    if isinstance(code, bytes) and (LOCAL_SET not in code or LOCAL_GET not in code):
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    from crank_lang.backends.shared.wasm_binary import LOCATION_MARK_BIT, is_line_mark
    kept, start, count = [], 0, len(instructions)
    for index, (op, immediate, raw) in enumerate(instructions):
        if op != LOCAL_SET:
            continue
        # The line marks of a debug build stand between statements and are
        # no code: the pair is merged across them, and they go in front.
        after = index + 1
        while after + 1 < count and is_line_mark(instructions[after][2], instructions[after + 1][2]):
            after += 2
        if after == count or instructions[after][0] != LOCAL_GET or instructions[after][1] != immediate:
            continue
        # Only marks and a local.get can be consumed here, so no local.set
        # visited by the loop can overlap a previous replacement.
        kept.extend(instructions[start:index])
        after_write = []
        for mark in range(index + 1, after, 2):
            # Storage transitions describe the completed write.
            if instructions[mark][2][5] & (LOCATION_MARK_BIT >> 28):
                after_write += instructions[mark:mark + 2]
            else:
                kept += instructions[mark:mark + 2]
        kept.append([LOCAL_TEE, immediate, bytes([LOCAL_TEE]) + raw[1:]])
        kept += after_write
        start = after + 1
    if not start:
        return bytes(code)
    kept.extend(instructions[start:])
    merged = b''.join([item[2] for item in kept])
    _remember(merged, kept)
    return merged


_LOCAL_WRITES = (LOCAL_SET, LOCAL_TEE)
_COPY_BOUNDARIES = (BLOCK, LOOP, IF, ELSE, END, BR, BR_IF, BR_TABLE, RETURN, UNREACHABLE)


def coalesce_tee_copies(instructions, params):
    """Combine the only writes to two locals when they take the same value.

    Non-parameter locals start at zero. No branch or trap can separate a
    local.tee from the adjacent write to its copy. They therefore agree on
    every path, even before the pair executes or when a loop repeats it.
    Keep the final write's stack effect and let local compaction drop the
    redundant slot. A debugger needs separate slots and skips this pass.
    """
    writes, pairs = {}, []
    for at, (op, slot, _) in enumerate(instructions):
        if op not in _LOCAL_WRITES or slot < params:
            continue
        writes[slot] = at if slot not in writes else None
        if at and instructions[at - 1][0] == LOCAL_TEE:
            source = instructions[at - 1][1]
            if source >= params:
                pairs.append((at, source, slot))
    aliases, removed = {}, set()
    for at, source, slot in pairs:
        if writes[source] == at - 1 and writes[slot] == at:
            # Consecutive tees can feed a whole chain of copies.
            aliases[slot] = aliases.get(source, source)
            removed.add(at - 1)
    if not aliases:
        return instructions
    result = []
    for at, item in enumerate(instructions):
        if at in removed:
            continue
        op, slot, _ = item
        if LOCAL_GET <= op <= LOCAL_TEE and slot in aliases:
            slot = aliases[slot]
            item = [op, slot, bytes((op,)) + _encode_u32(slot)]
        result.append(item)
    return result


def remove_local_copies(code):
    """Replace straight-line reads of a copy with reads of its unchanged source.

    Count destination reads while tracking candidate copies. A prior
    read prevents a new candidate. Remove a copy only when every read
    was covered by this particular assignment before any write to the source
    or destination. Every control-flow boundary discards the proof. A plain
    trap guard has no taken path that can reach its end, so its fallthrough
    may retain the copy. A call cannot write the caller's Wasm locals, even
    if it writes a Crank local stored in memory.
    """
    if LOCAL_GET not in code or (LOCAL_SET not in code and LOCAL_TEE not in code):
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    reads, writes, copies = {}, {}, {}
    candidates = []
    index, count = 0, len(instructions)
    while index < count:
        op, local, raw = instructions[index]
        if op == IF and raw == b'\x04\x40' and index + 2 < count and (
                instructions[index + 1][0] == UNREACHABLE and instructions[index + 2][0] == END):
            index += 3
            continue
        if op in _COPY_BOUNDARIES:
            copies.clear()
        elif op == LOCAL_GET:
            reads[local] = reads.get(local, 0) + 1
            following = instructions[index + 1] if index + 1 < count else None
            if following is not None and following[0] in _LOCAL_WRITES:
                destination = following[1]
                if destination != local:
                    writes[destination] = index + 1
                    copies.pop(destination, None)
                    if destination not in reads:
                        copy = (local, writes.get(local), index, [])
                        copies[destination] = copy
                        candidates.append(copy)
                    # Keep copy sources fixed. Substituting into a second copy
                    # would need to extend the first source's live range.
                    index += 2
                    continue
            copy = copies.get(local)
            if copy is not None:
                source, version, _, uses = copy
                if writes.get(source) == version:
                    uses.append(index)
        elif op in _LOCAL_WRITES:
            writes[local] = index
            copies.pop(local, None)
        index += 1
    # Only now do we know whether a later read escaped each copy's live
    # range. An unread destination can have several removable writes.
    replacements = {}
    for _, _, start, uses in candidates:
        op, destination, _ = instructions[start + 1]
        if len(uses) != reads.get(destination, 0):
            continue
        replacements[start + 1] = None
        if op == LOCAL_SET:
            replacements[start] = None
        for use in uses:
            replacements[use] = instructions[start]
    if not replacements:
        return code
    kept = []
    for at, original in enumerate(instructions):
        row = replacements.get(at, original)
        if row is not None:
            kept.append(row)
    code = b''.join([item[2] for item in kept])
    _remember(code, kept)
    return code


_I32_CONST, _I32_ADD = 0x41, 0x6a
# Largest constant folded into a memarg offset. A field offset is far below
# it; a constant that is itself an address (a negative or wrapping index may
# be added to one) is at or above it, and stays an explicit i32.add.
FOLD_LIMIT = 1024


def _stack_effect(op):
    """(pops, pushes) of a straight-line instruction, or None to stop."""
    if op in (LOCAL_GET, GLOBAL_GET) or 0x41 <= op <= 0x44:
        return 0, 1
    if op == LOCAL_TEE or 0x28 <= op <= 0x35:
        return 1, 1
    if op == LOCAL_SET:
        return 1, 0
    if 0x36 <= op <= 0x3e:
        return 2, 0
    if (op in (0x45, 0x50) or 0x67 <= op <= 0x69 or 0x79 <= op <= 0x7b or 0x8b <= op <= 0x91
            or 0x99 <= op <= 0x9f or 0xa7 <= op <= 0xc4):
        return 1, 1
    if 0x46 <= op <= 0xa6:
        return 2, 1
    return None


def _small_const(raw):
    """Value of an i32.const when it is in [0, FOLD_LIMIT), else None."""
    value, position = _leb(raw, 1)
    if raw[position - 1] & 0x40 or value >= FOLD_LIMIT:
        return None
    return value


def _encode_u32(value):
    out = bytearray()
    while True:
        byte = value & 0x7f
        value >>= 7
        if not value:
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def fold_offsets(code):
    """code with `base; i32.const c; i32.add` feeding a load or store address
    rewritten to the memarg offset.

    The effective address is base + offset without i32 wrapping, so the two
    forms differ only when base + c wraps; c is a small non-negative field
    offset added to an address, which cannot. A store's value is skipped by
    stack depth over straight-line instructions only, so no branch can land
    inside a rewritten sequence."""
    if _I32_ADD not in code:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    kept = []
    changed = False
    for instruction in instructions:
        op, _, raw = instruction
        kept.append(instruction)
        if not 0x28 <= op <= 0x3e:
            continue
        flags, position = _leb(raw, 1)
        if flags & 0x40:
            continue
        offset, _ = _leb(raw, position)
        while True:
            # Find the instruction that leaves the address on the stack.
            at, need = len(kept) - 2, 1 if op >= 0x36 else 0
            while need and at >= 0:
                effect = _stack_effect(kept[at][0])
                if effect is None or effect[1] > need:
                    at = -1
                    break
                need += effect[0] - effect[1]
                at -= 1
            if need or at < 1 or kept[at][0] != _I32_ADD or kept[at - 1][0] != _I32_CONST:
                break
            constant = _small_const(kept[at - 1][2])
            if constant is None or offset + constant >= FOLD_LIMIT * 64:
                break
            offset += constant
            del kept[at - 1:at + 1]
            changed = True
            kept[-1] = [op, None, raw[:position] + _encode_u32(offset)]
    if not changed:
        return code
    folded = b''.join([item[2] for item in kept])
    _remember(folded, kept)
    return folded


_FULL_STORES = {0x36: 0x28, 0x37: 0x29}
_CALL_INDIRECT = 0x11
_I32_EQZ, _I32_LOAD8_U, _I32_WRAP = 0x45, 0x2d, 0xa7


def forward_loads(code):
    """code with a full-width i32 or i64 load through a local replaced by a
    read of the local known to hold that memory value.

    `local.get p; local.get v; store` and `local.get p; load; local.set x`
    each record what the cell at p plus the memarg offset holds. The record
    dies at any other store, call or bulk memory instruction, since those may
    write the cell, and at a write of either local. A loop starts with no
    records. A block or if ends with the records it started with when none of
    them died inside it, which covers every branch to its end, and with none
    otherwise. The replaced load cannot trap: an access of the same address
    and width already succeeded.

    A byte load at `local.get a; local.get b; i32.wrap_i64; i32.add` kept in
    a local is reused the same way while a, b and that local are unwritten.
    `if (result i32) T else i32.const 0 end; i32.eqz; br_if` falls through
    only after T ran to its end, so when T holds no branch the records at the
    end of T hold after it."""
    # These bytes are required opcodes. A hit inside an immediate only
    # sends us through the ordinary instruction checks.
    if LOCAL_GET not in code or (0x28 not in code and 0x29 not in code and _I32_LOAD8_U not in code):
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    facts, frames, kept, start = {}, [], [], 0

    def kill(dead):
        for key in dead:
            del facts[key]
        if dead:
            for frame in frames:
                frame[1] = True

    count, index = len(instructions), 0
    while index < count:
        op, immediate, raw = instructions[index]
        following = instructions[index + 1] if index + 1 < count else None
        span = 0
        if op == LOCAL_GET and following is not None and following[0] in (0x28, 0x29):
            span, bases = 2, (immediate,)
        elif (op == LOCAL_GET and index + 4 < count and following[0] == LOCAL_GET
              and instructions[index + 2][0] == _I32_WRAP and instructions[index + 3][0] == _I32_ADD
              and instructions[index + 4][0] == _I32_LOAD8_U):
            span, bases = 5, (immediate, following[1])
        if span:
            load = instructions[index + span - 1]
            key = (bases, load[0], load[2][1:])
            source = facts.get(key)
            if source is not None:
                # Copy unchanged spans only when a load actually forwards.
                kept.extend(instructions[start:index])
                kept.append([LOCAL_GET, source, bytes([LOCAL_GET]) + _encode_u32(source)])
                start = index + span
            index += span
            target = instructions[index] if index < count else None
            if target is not None and target[0] in (LOCAL_SET, LOCAL_TEE):
                index += 1
                kill([known for known, value in facts.items() if target[1] in known[0] or target[1] == value])
                if target[1] not in bases and key not in facts:
                    facts[key] = target[1]
            continue
        index += 1
        if op == BLOCK or op == IF:
            frames.append([dict(facts), False, False, None, immediate if op == IF else None])
        elif op == LOOP:
            kill(list(facts))
            frames.append([{}, False, False, None, None])
        elif op in (BR, BR_IF, BR_TABLE):
            for frame in frames:
                frame[2] = True
        elif op == ELSE:
            if not frames:
                return code
            if not frames[-1][2]:
                frames[-1][3] = (dict(facts), index)
            facts.clear()
            facts.update(frames[-1][0])
        elif op == END:
            if frames:
                entry, dirty, _, taken, kind = frames.pop()
                facts.clear()
                if (kind == 0x7f and taken is not None and taken[1] == index - 2
                        and instructions[index - 2][2] == b'\x41\x00' and index + 1 < count
                        and instructions[index][0] == _I32_EQZ and instructions[index + 1][0] == BR_IF):
                    facts.update(taken[0])
                elif not dirty:
                    facts.update(entry)
        elif 0x36 <= op <= 0x3e or op in (CALL, _CALL_INDIRECT) or op > 0xff:
            kill(list(facts))
            if (op in _FULL_STORES and index >= 3 and instructions[index - 2][0] == LOCAL_GET
                    and instructions[index - 3][0] == LOCAL_GET):
                facts[((instructions[index - 3][1],), _FULL_STORES[op], raw[1:])] = instructions[index - 2][1]
        elif op == LOCAL_SET or op == LOCAL_TEE:
            kill([known for known, value in facts.items() if immediate in known[0] or immediate == value])
    if not start:
        return code
    kept.extend(instructions[start:])
    forwarded = b''.join([item[2] for item in kept])
    _remember(forwarded, kept)
    return forwarded


_OR_ARM = 4
_OR_SHAPE = bytes((IF, 0x7f, 0x41, 0x01, ELSE))


def flatten_or(code):
    """code with `a; if (result i32) i32.const 1 else b end` rewritten to
    `a; b; i32.or` when a and b are comparisons and b is a short run of
    local reads, constants and comparisons.

    Both sides are 0 or 1, so the or is the same value. b reads no memory and
    cannot trap, so evaluating it when a holds is unobservable, and it holds
    no branch or label, so removing the if moves no branch target."""
    # Every rewrite starts at `if (result i32); i32.const 1; else`, whose bytes are fixed.
    if _OR_SHAPE not in code:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    # comparison: the instruction in front, as rewritten, leaves 0 or 1.
    kept, start, comparison = [], 0, False
    count, index = len(instructions), 0
    while index < count:
        op, immediate, _ = instructions[index]
        if (op == IF and immediate == 0x7f and comparison and index + 2 < count
                and instructions[index + 1][2] == b'\x41\x01' and instructions[index + 2][0] == ELSE):
            end = index + 3
            while (end < count and end - index - 3 <= _OR_ARM
                   and (instructions[end][0] in (LOCAL_GET, 0x41, 0x42) or 0x45 <= instructions[end][0] <= 0x5a)):
                end += 1
            arm = instructions[index + 3:end]
            depth = 0
            for item in arm:
                pops, pushes = _stack_effect(item[0])
                depth = depth - pops + pushes if depth >= pops else -count
            if (end < count and instructions[end][0] == END and arm and 0x45 <= arm[-1][0] <= 0x5a
                    and depth == 1):
                kept.extend(instructions[start:index])
                kept.extend(arm)
                kept.append([_I32_OR, None, b'\x72'])
                start = index = end + 1
                comparison = True
                continue
        comparison = 0x45 <= op <= 0x66
        index += 1
    return _spliced(code, instructions, kept, start)


_I32_EQ, _I32_OR, _MASK_TERMS = 0x46, 0x72, 3
_EQ_THEN_OR = bytes((_I32_EQ, _I32_OR))


def _encode_s64(value):
    if value >= 1 << 63:
        value -= 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7f
        value >>= 7
        if (value == 0 and not byte & 0x40) or (value == -1 and byte & 0x40):
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def mask_tests(code):
    """code with `x == c1 or x == c2 or ...` over one i32 local and three or
    more constants below 64 rewritten to one bit test:
    `(x < 64) & (mask >> x)`, where bit c of mask is set for each constant.

    The input is the i32.or chain flatten_or leaves. i64.shr_u takes its count
    modulo 64, so the low bit of the shifted mask is the answer only for x
    below 64; the comparison is 0 above it, as every equality was, and its 0
    or 1 also selects that low bit. Testing the range first keeps a leading
    local.tee on the stack and lets tee_pairs combine a preceding local.set
    with a leading local.get. Only the shift then reloads the value."""
    # A chain of three terms holds an i32.eq directly in front of an i32.or.
    if _EQ_THEN_OR not in code:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code

    def term(at, local):
        """The constant of `[local.get local;] i32.const c; i32.eq` at at."""
        if local is not None:
            if at >= count or instructions[at][0] != LOCAL_GET or instructions[at][1] != local:
                return None
            at += 1
        if at + 1 >= count or instructions[at][0] != _I32_CONST or instructions[at + 1][0] != _I32_EQ:
            return None
        raw = instructions[at][2]
        return raw[1] if len(raw) == 2 and raw[1] < 0x40 else None

    kept, start = [], 0
    count, index = len(instructions), 0
    while index < count:
        op, immediate, _ = instructions[index]
        if op in (LOCAL_GET, LOCAL_TEE):
            first = term(index + 1, None)
            constants, at = [first], index + 3
            while first is not None:
                constant = term(at, immediate)
                if constant is None or at + 3 >= count or instructions[at + 3][0] != _I32_OR:
                    break
                constants.append(constant)
                at += 4
            if len(constants) >= _MASK_TERMS:
                mask = 0
                for constant in constants:
                    mask |= 1 << constant
                # The first read or tee of the local stays.
                kept.extend(instructions[start:index + 1])
                kept += ([_I32_CONST, None, b'\x41\xc0\x00'], [_I32_LT_U, None, b'\x49'],
                         [0x42, None, b'\x42' + _encode_s64(mask)],
                         [LOCAL_GET, immediate, bytes([LOCAL_GET]) + _encode_u32(immediate)],
                         [0xad, None, b'\xad'], [0x88, None, b'\x88'],
                         [_I32_WRAP, None, b'\xa7'], [0x71, None, b'\x71'])
                start = index = at
                continue
        index += 1
    return _spliced(code, instructions, kept, start)


# local.get C; local.tee X; local.get P; i64.load; i64.ge_u; if unreachable end;
# local.get P; i32.load; local.get X; i32.wrap_i64; i32.add; i32.load8_u; local.tee V
# (or local.set V when the byte is not used at once)
_CHECKED_BYTE = (LOCAL_GET, LOCAL_TEE, LOCAL_GET, 0x29, 0x5a, IF, UNREACHABLE, END,
                 LOCAL_GET, 0x28, LOCAL_GET, 0xa7, 0x6a, 0x2d, LOCAL_TEE)
_MEMORY_WRITES = frozenset(range(0x36, 0x3f)) | {CALL, _CALL_INDIRECT, MEMORY_COPY, MEMORY_FILL, 0x40}
# Each of the two non-overlapping loads must have both fixed sequences.
# Leave the local indices and memory arguments to the decoded check.
_CHECKED_BYTE_GUARD = bytes((0x5a, IF, 0x40, UNREACHABLE, END))
_CHECKED_BYTE_ACCESS = bytes((0xa7, 0x6a, 0x2d))


def _checked_byte(instructions, index):
    """(key, index local, value local) of a bounds-checked byte load at index, else None.

    The slice descriptor is at P: its i64 length is checked against the index
    C, then the byte at data + C is loaded and kept in V."""
    span = len(_CHECKED_BYTE)
    if index + span > len(instructions) or instructions[index + 1][0] != LOCAL_TEE:
        return None
    window = instructions[index:index + span]
    if any(item[0] != op for item, op in zip(window[:-1], _CHECKED_BYTE[:-1])):
        return None
    c, x, p = window[0][1], window[1][1], window[2][1]
    if window[-1][0] not in (LOCAL_TEE, LOCAL_SET):
        return None
    if window[5][1] != 0x40 or window[8][1] != p or window[10][1] != x or window[14][1] in (c, x, p):
        return None
    key = (c, p, window[3][2], window[9][2], window[13][2])
    return key, x, window[14][1]


def reuse_checked_byte_loads(code):
    """code with a repeated bounds-checked byte load replaced by the local
    that already holds the byte.

    After inlining, for c in code_points(t) expands item() and then advance()
    as two blocks, and each starts by checking the cursor against the length
    and loading the lead byte. A load at the start of a block runs on every
    path through that block, so its value local still holds the byte after the
    block ends, until the index, the descriptor or the value local is written,
    memory may be written (a store, call or bulk operation), the enclosing
    region ends or an else starts another arm. A loop header starts with no
    facts. The replaced check cannot trap: the same check already passed."""
    if code.count(_CHECKED_BYTE_GUARD) < 2 or code.count(_CHECKED_BYTE_ACCESS) < 2:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    reads = {}
    for op, immediate, _ in instructions:
        if op == LOCAL_GET:
            reads[immediate] = reads.get(immediate, 0) + 1
    facts, depth, kept, start = {}, 0, [], 0
    count, index = len(instructions), 0
    while index < count:
        op, immediate, _ = instructions[index]
        # Every checked byte load starts with local.get.
        found = _checked_byte(instructions, index) if op == LOCAL_GET else None
        if found is not None:
            key, x, v = found
            # Writes of other locals inside the window: only X and V.
            for known in [k for k, fact in facts.items() if fact[0] in (x, v) or x in k[:2] or v in k[:2]]:
                del facts[known]
            source = facts.get(key)
            span = len(_CHECKED_BYTE)
            if source is not None and reads.get(x, 0) == 1:
                kept.extend(instructions[start:index])
                kept.append([LOCAL_GET, source[0], bytes([LOCAL_GET]) + _encode_u32(source[0])])
                # The write of V, the last instruction of the load, stays.
                start = index + span - 1
                del facts[key]
                facts[key] = (v, depth)
            else:
                opened = index > 0 and instructions[index - 1][0] == BLOCK
                facts[key] = (v, depth - 1 if opened else depth)
            index += span
            continue
        index += 1
        if op in (BLOCK, IF):
            depth += 1
        elif op == LOOP:
            depth += 1
            facts.clear()
        elif op == ELSE:
            facts = {k: f for k, f in facts.items() if f[1] < depth}
        elif op == END:
            depth -= 1
            facts = {k: f for k, f in facts.items() if f[1] <= depth}
        elif op in (LOCAL_SET, LOCAL_TEE):
            facts = {k: f for k, f in facts.items() if immediate not in k[:2] and immediate != f[0]}
        elif op in _MEMORY_WRITES or op == 0xfc00 | 0x0f or (op >> 8) == 0xfc and op not in (0xfc00 | 0x00, 0xfc00 | 0x01):
            facts.clear()
    return _spliced(code, instructions, kept, start)


def _signed_leb(raw):
    """Value of the signed LEB128 immediate of an i32.const or i64.const."""
    value = shift = 0
    for byte in raw[1:]:
        value |= (byte & 0x7f) << shift
        shift += 7
        if byte < 0x80:
            if byte & 0x40:
                value -= 1 << shift
            return value
    raise Unsupported('Truncated constant')


# (const, and, ge_u) opcodes of i32 and i64.
_MASK_RANGE_OPS = ((0x41, 0x71, 0x4f), (0x42, 0x83, 0x5a))
_MASKED_SET = tuple(bytes((shape[1], LOCAL_SET)) for shape in _MASK_RANGE_OPS)


def drop_masked_range_checks(code):
    """code without a trap guard that a mask already rules out.

        const K; and; local.set S; (local.set A)*;
        local.get S; const C; ge_u; if unreachable end

    S is x & K, so it is at most K; when 0 <= K < C the guard never traps and
    the four instructions from local.get S go. A variable shift such as
    WIDTHS >> ((lead >> 3) & 30) carries exactly this guard (the amount must
    be below the bit width), so a masked shift amount costs no check."""
    # The mask is an `and` directly in front of a local.set, i32 or i64.
    if _MASKED_SET[0] not in code and _MASKED_SET[1] not in code:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    kept, start, index, count = [], 0, 0, len(instructions)
    while index < count:
        op, _, raw = instructions[index]
        index += 1
        shape = next((s for s in _MASK_RANGE_OPS if s[0] == op), None)
        if (shape is None or index + 1 >= count or instructions[index][0] != shape[1]
                or instructions[index + 1][0] != LOCAL_SET):
            continue
        mask, local = _signed_leb(raw), instructions[index + 1][1]
        cursor = index + 2
        while cursor < count and instructions[cursor][0] == LOCAL_SET and instructions[cursor][1] != local:
            cursor += 1
        guard = instructions[cursor:cursor + 6]
        if (len(guard) < 6 or guard[0][0] != LOCAL_GET or guard[0][1] != local or guard[1][0] != shape[0]
                or guard[2][0] != shape[2] or guard[3][0] != IF or guard[3][1] != 0x40
                or guard[4][0] != UNREACHABLE or guard[5][0] != END):
            continue
        if not 0 <= mask < _signed_leb(guard[1][2]):
            continue
        kept.extend(instructions[start:cursor])
        start = index = cursor + 6
    return _spliced(code, instructions, kept, start)


_BRANCHES = frozenset((BR, BR_IF, BR_TABLE, RETURN))
_I32_LT_U = 0x49
_WIDTH_ARM = bytes((_I32_LT_U, IF, 0x40))
_WIDTH_END = bytes((END, LOCAL_SET))
_WIDTH_STARTS = (bytes((BLOCK, 0x7f, LOCAL_GET)), bytes((BLOCK, 0x7e, LOCAL_GET)))


def _matching_end(instructions, index):
    """Index of the end that closes the block, loop or if at index."""
    depth = 0
    for position in range(index, len(instructions)):
        op = instructions[position][0]
        if op in (BLOCK, LOOP, IF):
            depth += 1
        elif op == END:
            depth -= 1
            if depth == 0:
                return position
    return None


def _straight(instructions, start, stop):
    """True when [start, stop) is balanced and branches nowhere."""
    depth = 0
    for op, _, _ in instructions[start:stop]:
        if op in _BRANCHES or op == ELSE:
            return False
        if op in (BLOCK, LOOP, IF):
            depth += 1
        elif op == END:
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _width_chain(instructions, block):
    """The block at index as a chain on one byte local, else None.

        block T; PREFIX;
        (local.get V; i32.const K; i32.lt_u; if; ARM; br 1; end)*
        TAIL; br 0; end

    Returns (end, prefix range, [(compare local, K raw, arm range)], tail
    range). ARM and TAIL leave the block's value and branch nowhere else."""
    end = _matching_end(instructions, block)
    if end is None or instructions[end - 1][0] != BR or instructions[end - 1][1] != 0:
        return None
    position, arms = block + 1, []
    # The prefix runs to the first compare at the block's own depth.
    depth = 0
    while position < end:
        op = instructions[position][0]
        if (depth == 0 and op == LOCAL_GET and position + 3 < end and instructions[position + 1][0] == _I32_CONST
                and instructions[position + 2][0] == _I32_LT_U and instructions[position + 3][0] == IF):
            break
        if (depth == 0 and op == LOCAL_TEE and position + 3 < end and instructions[position + 1][0] == _I32_CONST
                and instructions[position + 2][0] == _I32_LT_U and instructions[position + 3][0] == IF):
            break
        if op in _BRANCHES or op == ELSE:
            return None
        if op in (BLOCK, LOOP, IF):
            depth += 1
        elif op == END:
            depth -= 1
        position += 1
    prefix = (block + 1, position)
    while position < end:
        first = instructions[position]
        if not (first[0] in (LOCAL_GET, LOCAL_TEE) and position + 3 < end
                and instructions[position + 1][0] == _I32_CONST and instructions[position + 2][0] == _I32_LT_U
                and instructions[position + 3][0] == IF and instructions[position + 3][1] == 0x40):
            break
        close = _matching_end(instructions, position + 3)
        if close is None or close >= end or instructions[close - 1][0] != BR or instructions[close - 1][1] != 1:
            return None
        if not _straight(instructions, position + 4, close - 1):
            return None
        arms.append((first[0], first[1], instructions[position + 1][2], (position + 4, close - 1)))
        position = close + 1
    if not arms or not _straight(instructions, position, end - 1):
        return None
    return end, prefix, arms, (position, end - 1)


def _height(instructions, start, stop):
    """Net values [start, stop) leaves on the stack, or None when unknown.

    Nested void blocks and ifs count as their condition only; their bodies
    must leave nothing."""
    height, depth = 0, 0
    for op, immediate, _ in instructions[start:stop]:
        if op in (BLOCK, LOOP, IF):
            if immediate != 0x40:
                return None
            if depth == 0 and op == IF:
                height -= 1
            depth += 1
            continue
        if op == END:
            depth -= 1
            continue
        if op == UNREACHABLE:
            continue
        effect = _stack_effect(op)
        if effect is None:
            return None
        if depth == 0:
            height += effect[1] - effect[0]
    return height


def _writes(instructions, start, stop, local):
    return any(op in (LOCAL_SET, LOCAL_TEE) and immediate == local for op, immediate, _ in instructions[start:stop])


def thread_width_chains(code):
    """code with a second branch chain on the same byte folded into the first.

    for c in code_points(t) inlines item() and then advance(); both branch on
    the lead byte against the same widths (< 128, < 224, < 240), so the
    second chain repeats a decision the first has already taken:

        block i32  PREFIX; (V < K: ARM; br 1)*; TAIL; br 0  end; local.set R
        block i64  (W < K: ADV; br 1)*; ADV_TAIL; br 0      end; local.set C

    becomes one chain whose arm i runs ARM, sets R, runs ADV and sets C. The
    second chain compares local.get V (first as local.get V; local.tee W,
    then local.get W) with the same constants in the same order, V is not
    written after PREFIX, and no arm branches anywhere but out of its block,
    so the arm the second chain takes is always the one the first took."""
    # Both chains require at least one arm and end with end, local.set.
    # Only the second must start with local.get. A hit in an immediate
    # merely sends the candidate through the complete decoded proof.
    if (code.count(_WIDTH_ARM) < 2 or code.count(_WIDTH_END) < 2
            or (_WIDTH_STARTS[0] not in code and _WIDTH_STARTS[1] not in code)):
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    reads = {}
    for op, immediate, _ in instructions:
        if op == LOCAL_GET:
            reads[immediate] = reads.get(immediate, 0) + 1
    kept, start, index, count = [], 0, 0, len(instructions)
    while index < count:
        op, immediate, _ = instructions[index]
        rewritten = None
        if op == BLOCK and immediate in (0x7f, 0x7e):
            rewritten = _thread_at(instructions, index, reads)
        if rewritten is None:
            index += 1
            continue
        kept.extend(instructions[start:index])
        piece, index = rewritten
        kept.extend(piece)
        start = index
    return _spliced(code, instructions, kept, start)


def _thread_at(instructions, index, reads):
    """(instructions of the one chain, index after both) for two chains at
    index that thread_width_chains() folds, else None."""
    first = _width_chain(instructions, index)
    if first is None:
        return None
    end, prefix, arms, tail = first
    if end + 3 >= len(instructions) or instructions[end + 1][0] != LOCAL_SET:
        return None
    result = instructions[end + 1][1]
    second_block = end + 2
    if instructions[second_block][0] != BLOCK or instructions[second_block][1] not in (0x7f, 0x7e):
        return None
    # The second chain starts local.get V; local.tee W; i32.const K; ...
    if instructions[second_block + 1][0] != LOCAL_GET:
        return None
    second = _width_chain(instructions, second_block)
    if second is None:
        return None
    end2, prefix2, arms2, tail2 = second
    if end2 + 1 >= len(instructions) or instructions[end2 + 1][0] != LOCAL_SET:
        return None
    target = instructions[end2 + 1][1]
    # The first compare may be the local.tee that keeps the loaded byte.
    value = arms[0][1]
    if any(kind != LOCAL_GET or local != value for kind, local, _, _ in arms[1:]):
        return None
    if _writes(instructions, prefix[1] + 1, end, value) or len(arms) != len(arms2):
        return None
    if any(a[2] != b[2] for a, b in zip(arms, arms2)):
        return None
    # Second prefix: exactly local.get V, then the first compare is local.tee W.
    if prefix2 != (second_block + 1, second_block + 2) or instructions[second_block + 1][1] != value:
        return None
    alias = None
    if arms2[0][0] == LOCAL_TEE:
        alias = arms2[0][1]
        if any(kind != LOCAL_GET or local != alias for kind, local, _, _ in arms2[1:]):
            return None
    elif any(kind != LOCAL_GET or local != value for kind, local, _, _ in arms2):
        return None
    if alias is not None and (alias in (value, result, target)
                              or _writes(instructions, second_block + 3, end2, alias)):
        return None
    if result in (value, target) or target == value or _writes(instructions, second_block, end2, value):
        return None
    if _writes(instructions, second_block, end2, result) or _writes(instructions, index, end, target):
        return None

    # A br out of a block drops extra values; nested if/else would not, so
    # each arm must leave exactly its one value and each prefix only what
    # its first compare consumes.
    spans = [span for *_, span in arms] + [tail] + [span for *_, span in arms2] + [tail2]
    if any(_height(instructions, *span) != 1 for span in spans):
        return None
    if _height(instructions, *prefix) != (1 if arms[0][0] == LOCAL_TEE else 0):
        return None

    def body(span):
        return instructions[span[0]:span[1]]

    def access(kind, local):
        return [kind, local, bytes([kind]) + _encode_u32(local)]

    set_result, set_target = access(LOCAL_SET, result), access(LOCAL_SET, target)
    # Arms nest as if/else, as a hand-written chain would: no block to enter
    # and no br to leave it. Nothing in the arms branches, so no depth moves.
    out = list(body(prefix))
    # When W is read outside the folded compares, give it V as the second chain did.
    copy_alias = ()
    if alias is not None and reads.get(alias, 0) > len(arms2) - 1:
        copy_alias = access(LOCAL_GET, value), access(LOCAL_SET, alias)
    for (kind, local, constant, span), (_, _, _, span2) in zip(arms, arms2):
        out += (access(kind, local), [_I32_CONST, None, constant], [_I32_LT_U, None, b'\x49'],
                [IF, 0x40, b'\x04\x40'])
        out += body(span)
        out.append(set_result)
        out += copy_alias
        out += body(span2)
        out += (set_target, [ELSE, None, b'\x05'])
    out += body(tail)
    out.append(set_result)
    out += copy_alias
    out += body(tail2)
    out.append(set_target)
    out += [[END, None, b'\x0b']] * len(arms)
    return out, end2 + 2


# Integer comparisons and their complements, i32 then i64: eq/ne, lt_s/ge_s,
# lt_u/ge_u, gt_s/le_s and gt_u/le_u. Float comparisons are left out: with a
# NaN operand both a comparison and its opposite are false.
_INVERSE = {}
for _base in (0x46, 0x51):
    for _one, _other in ((0, 1), (2, 8), (3, 9), (4, 6), (5, 7)):
        _INVERSE[_base + _one] = _base + _other
        _INVERSE[_base + _other] = _base + _one
del _base, _one, _other


def _exit_arm(instructions, start):
    """(else index, arm with outer branch depths lowered by one) for the
    `if (result i32)` at start when it is `if T else i32.const 0 end`
    followed by `i32.eqz; br_if`, else None.

    T may hold whole blocks, trap guards and branches. A branch to the if
    itself would need the if's label, and a br_table is not rewritten."""
    depth, arm = 0, []
    for position in range(start + 1, len(instructions)):
        item = instructions[position]
        op = item[0]
        if op in (BLOCK, LOOP, IF):
            depth += 1
        elif op == END:
            if depth == 0:
                return None
            depth -= 1
        elif op == ELSE and depth == 0:
            if (position + 4 >= len(instructions) or instructions[position + 1][2] != b'\x41\x00'
                    or instructions[position + 2][0] != END or instructions[position + 3][0] != _I32_EQZ
                    or instructions[position + 4][0] != BR_IF):
                return None
            return position, arm
        elif op == BR or op == BR_IF:
            if item[1] == depth:
                return None
            if item[1] > depth:
                item = [op, item[1] - 1, bytes([op]) + _encode_u32(item[1] - 1)]
        elif op == BR_TABLE:
            return None
        arm.append(item)
    return None


def _branch_unless(out):
    """Append to out the test that leaves a following br_if taken when the
    i32 the instructions in out leave is zero."""
    if out and out[-1][0] in _INVERSE:
        op = _INVERSE[out[-1][0]]
        out[-1] = [op, None, bytes([op])]
    elif out and out[-1][0] == _I32_EQZ:
        # br_if tests for nonzero, which a second i32.eqz would only restore.
        out.pop()
    else:
        out.append([_I32_EQZ, None, bytes([_I32_EQZ])])


def branch_and_exits(code):
    """code with `a; if (result i32) T else i32.const 0 end; i32.eqz; br_if L`
    rewritten to `a; i32.eqz; br_if L; T; i32.eqz; br_if L`: the exit test of
    a loop whose condition is a short-circuit `and`.

    When a is zero the if gave zero and the branch was taken, as it is now
    before T runs. Otherwise T runs once and its value decides the same
    branch. T keeps its instructions and their order, so every load, check
    and trap in it happens exactly when it did. L is counted from outside
    the if both times; branches in T that leave the if cross one label fewer.
    The operand stack under a and under T's value is the one br_if L had, so
    the label receives what it did. A chain a and b and c is rewritten from
    its last term, which leaves the next if in front of an i32.eqz; br_if.

    An integer comparison in front of a new i32.eqz becomes its complement,
    and an i32.eqz in front of one is dropped instead: br_if only tests for
    nonzero."""
    # Skip decoding functions without the required else, zero, end, eqz,
    # br_if sequence. A match in immediate data still needs the full check.
    if b"\x05\x41\x00\x0b\x45\x0d" not in code:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    changed = False
    for index in range(len(instructions) - 1, 0, -1):
        if instructions[index][0] != IF or instructions[index][1] != 0x7f:
            continue
        found = _exit_arm(instructions, index)
        if found is None:
            continue
        otherwise, arm = found
        if not arm:
            continue
        if not changed:
            # The decoded rows are borrowed until the first rewrite.
            instructions = list(instructions)
            changed = True
        exit_branch = instructions[otherwise + 4]
        # The condition stays in place: only its own last instruction is read.
        head = instructions[max(index - 2, 0):index]
        base = len(head)
        _branch_unless(head)
        _branch_unless(arm)
        instructions[index - base:otherwise + 4] = head + [exit_branch] + arm
    if not changed:
        return code
    rewritten = b''.join([item[2] for item in instructions])
    _remember(rewritten, instructions)
    return rewritten


def complement_tests(code):
    """code with `integer comparison; i32.eqz` rewritten to the complementary
    comparison, and `i32.eqz; i32.eqz` dropped in front of br_if or if.

    An integer comparison leaves 0 or 1 and i32.eqz swaps them, which is the
    value its complement leaves from the same two operands: eq/ne, lt/ge and
    gt/le of the same width and signedness. Both instructions are adjacent,
    so no label lies between them and the operands, their loads and their
    traps are the ones evaluated before. A float comparison is left alone:
    with a NaN operand both a test and its opposite are false. The eqz tests
    i32.eqz and i64.eqz have no single complement and stay.

    Two i32.eqz in a row turn any nonzero value into 1, which br_if and if
    do not distinguish from the value itself, so there the pair is dropped.
    Elsewhere the pair stays, since the 0 or 1 may be stored or added.

    The exit test of `while a < b` is the common case: one instruction fewer
    each time the condition is evaluated."""
    if b"\x45" not in code:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    out, changed = [], False
    for position, item in enumerate(instructions):
        if item[0] == _I32_EQZ and out:
            before = out[-1][0]
            if before in _INVERSE:
                op = _INVERSE[before]
                out[-1] = [op, None, bytes([op])]
                changed = True
                continue
            if (before == _I32_EQZ and position + 1 < len(instructions)
                    and instructions[position + 1][0] in (BR_IF, IF)):
                out.pop()
                changed = True
                continue
        out.append(item)
    if not changed:
        return code
    rewritten = b''.join([item[2] for item in out])
    _remember(rewritten, out)
    return rewritten
