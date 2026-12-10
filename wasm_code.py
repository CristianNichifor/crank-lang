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
