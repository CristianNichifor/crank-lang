"""Decode the immediate operands of standard WebAssembly SIMD instructions.

This is binary decoding, not stack or memory validation or a cost model.
A reader supplies byte() and take(count), failing on truncated input. The
SIMD prefix has already been consumed when decode() is called.
"""

# Instruction encodings and immediate operands:
# https://webassembly.github.io/spec/core/binary/instructions.html#vector-instructions
_SIMD_RESERVED = frozenset((0x9a, 0xa2, 0xa5, 0xa6, 0xaf, 0xb0, 0xb2, 0xb3,
                            0xb4, 0xbb, 0xc2, 0xc5, 0xc6, 0xcf, 0xd0, 0xd2,
                            0xd3, 0xd4, 0xe2, 0xee))
_MEMORY_ALIGNMENT = dict(enumerate((4, 3, 3, 3, 3, 3, 3, 0, 1, 2, 3, 4)))
_MEMORY_ALIGNMENT.update(enumerate((0, 1, 2, 3, 0, 1, 2, 3, 2, 3), 0x54))
_LANE_COUNTS = dict(enumerate((16, 16, 16, 8, 8, 8, 4, 4, 2, 2, 4, 4, 2, 2), 0x15))
_LANE_COUNTS.update(enumerate((16, 8, 4, 2, 16, 8, 4, 2), 0x54))


def _unsigned_leb(reader, bits):
    value = 0
    for shift in range(0, bits, 7):
        byte = reader.byte()
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            if value >= 1 << bits:
                raise ValueError(f'Unsigned LEB128 exceeds {bits} bits in SIMD instruction')
            return value
    raise ValueError(f'Overlong {bits}-bit LEB128 in SIMD instruction')


def _memarg(reader, subopcode):
    flags = _unsigned_leb(reader, 32)
    alignment = flags & 0x3f
    if flags & ~0x7f or alignment > _MEMORY_ALIGNMENT[subopcode]:
        raise ValueError(f'Invalid SIMD memory alignment flags {flags:#x}')
    if flags & 0x40:
        _unsigned_leb(reader, 32)  # explicit memory index
    _unsigned_leb(reader, 64)  # the offset is encoded as u64


def decode(reader):
    """Consume one standard SIMD subopcode and its immediates, return its code."""
    subopcode = _unsigned_leb(reader, 32)
    if subopcode > 0xff or subopcode in _SIMD_RESERVED:
        raise ValueError(f'Unsupported 0xfd SIMD instruction {subopcode:#x}')
    if subopcode in _MEMORY_ALIGNMENT:
        _memarg(reader, subopcode)
    if subopcode == 0x0c:  # v128.const
        reader.take(16)
    elif subopcode == 0x0d:  # i8x16.shuffle
        if any(lane >= 32 for lane in reader.take(16)):
            raise ValueError('SIMD shuffle index outside 0..31')
    elif subopcode in _LANE_COUNTS:
        count = _LANE_COUNTS[subopcode]
        if reader.byte() >= count:
            raise ValueError(f'SIMD lane index outside 0..{count - 1}')
    return subopcode
