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


def decode(code):
    """Return [opcode, immediate, raw bytes] per instruction.

    0xfc-prefixed opcodes are reported as 0xfc00 | subopcode. The immediate is
    the index of local, global, call and branch instructions, the block type
    byte of block/loop/if (None for a type index), and None otherwise.
    """
    result, position, size = [], 0, len(code)
    try:
        while position < size:
            start = position
            op = code[position]
            position += 1
            immediate = None
            if 0x45 <= op <= 0xc4 or op in _BARE:
                pass
            elif op in _INDEXED:
                immediate, position = _leb(code, position)
            elif 0x28 <= op <= 0x3e:
                flags, position = _leb(code, position)
                if flags & 0x40:
                    _, position = _leb(code, position)
                _, position = _leb(code, position)
            elif op == 0x41 or op == 0x42:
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
            elif op == 0xfc:
                sub, position = _leb(code, position)
                op = 0xfc00 | sub
                if sub == 10:
                    position += 2
                elif sub == 11:
                    position += 1
                elif sub > 7:
                    raise Unsupported(f'Unsupported 0xfc instruction {sub}')
            else:
                raise Unsupported(f'Unsupported Wasm opcode 0x{op:02x}')
            result.append([op, immediate, code[start:position]])
    except IndexError:
        raise Unsupported('Truncated Wasm code') from None
    if position != size:
        raise Unsupported('Truncated Wasm code')
    return result


def tee_pairs(code):
    """code with each local.set immediately followed by local.get of the same
    local merged into one local.tee. No branch can land between the two."""
    try:
        instructions = decode(code)
    except Unsupported:
        return code
    out, index, count = bytearray(), 0, len(instructions)
    while index < count:
        op, immediate, raw = instructions[index]
        if (op == LOCAL_SET and index + 1 < count and instructions[index + 1][0] == LOCAL_GET
                and instructions[index + 1][1] == immediate):
            out += bytes([LOCAL_TEE]) + raw[1:]
            index += 2
            continue
        out += raw
        index += 1
    return bytes(out)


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
    try:
        instructions = decode(code)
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
    return b''.join(raw for _, _, raw in kept)


_FULL_STORES = {0x36: 0x28, 0x37: 0x29}
_CALL_INDIRECT = 0x11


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
    and width already succeeded."""
    try:
        instructions = decode(code)
    except Unsupported:
        return code
    facts, frames, out, changed = {}, [], bytearray(), False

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
        if op == LOCAL_GET and following is not None and following[0] in (0x28, 0x29):
            key = (immediate, following[0], following[2][1:])
            source = facts.get(key)
            if source is not None:
                out += bytes([LOCAL_GET]) + _encode_u32(source)
                changed = True
            else:
                out += raw + following[2]
            index += 2
            target = instructions[index] if index < count else None
            if target is not None and target[0] in (LOCAL_SET, LOCAL_TEE):
                out += target[2]
                index += 1
                kill([known for known, value in facts.items() if target[1] in (known[0], value)])
                if target[1] != immediate and key not in facts:
                    facts[key] = target[1]
            continue
        out += raw
        index += 1
        if op == BLOCK or op == IF:
            frames.append([dict(facts), False])
        elif op == LOOP:
            kill(list(facts))
            frames.append([{}, False])
        elif op == ELSE:
            if not frames:
                return code
            facts.clear()
            facts.update(frames[-1][0])
        elif op == END:
            if frames:
                entry, dirty = frames.pop()
                facts.clear()
                if not dirty:
                    facts.update(entry)
        elif 0x36 <= op <= 0x3e or op in (CALL, _CALL_INDIRECT) or op > 0xff:
            kill(list(facts))
            if (op in _FULL_STORES and index >= 3 and instructions[index - 2][0] == LOCAL_GET
                    and instructions[index - 3][0] == LOCAL_GET):
                facts[(instructions[index - 3][1], _FULL_STORES[op], raw[1:])] = instructions[index - 2][1]
        elif op == LOCAL_SET or op == LOCAL_TEE:
            kill([known for known, value in facts.items() if immediate in (known[0], value)])
    return bytes(out) if changed else code
