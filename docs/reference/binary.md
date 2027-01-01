# Fixed-width binary integers

Import `"core:binary"` to read or write integer fields at byte offsets in
caller-owned slices. The operations accept unaligned offsets, allocate no
storage and need no host grants.

Use `binary.read_u16(data, offset, order)` to read a `u16` and
`binary.write_u16(mut out, offset, value, order)` to write one. Replace
the suffix with the appropriate type from this table.

| Suffix | Width in bytes | Last argument |
| --- | --- | --- |
| `u8`, `i8` | 1 | Omit the order |
| `u16`, `i16` | 2 | `binary.Endian.Big` or `binary.Endian.Little` |
| `u32`, `i32` | 4 | Same |
| `u64`, `i64`, `usize` | 8 | Same |

Big endian puts the most significant byte first. Signed values use
two's complement. Every bit pattern is valid. Crank's `usize` occupies
eight bytes even on Wasm.

Offsets are zero-based `usize` values relative to the supplied slice.
A read returns the field value. A write returns the offset immediately
after the field, so successive writes can use the previous result.

```crk test
import "core:binary"

test "network header with a version and payload length" {
    mut header = [3]u8 { repeat 0 }
    let at = try binary.write_u8(mut header[0..], 0, 1)
    let end = try binary.write_u16(mut header[0..], at, 513, binary.Endian.Big)
    assert_equal(end, 3)
    assert_equal(header[1], 2)
    assert_equal(header[2], 1)
    assert_equal(try binary.read_u16(view(header), at, binary.Endian.Big), 513)
}
```

When the field offsets are fixed, write each call as a statement with
`try`. This propagates a write error and discards the returned offset.
In a function returning `i32`, use `catch { return 1 }` after each call
to return a failure status instead.

```crk test
import "core:binary"

fn write_header(out: mut []u8) -> binary.Error!void {
    try binary.write_u16(mut out, 0, 1, binary.Endian.Little)
    try binary.write_u16(mut out, 2, 513, binary.Endian.Little)
}

test "fixed offsets" {
    mut header = [4]u8 { repeat 0 }
    try write_header(mut header)
    assert_equal(try binary.read_u16(view(header), 2, binary.Endian.Little), 513)
}
```

If the offset is past the end or too few bytes remain, reads fail with
`binary.Error.IntegerTruncated` and writes fail with `binary.Error.NoRoom`.
A failed write leaves the entire slice unchanged. Earlier successful
writes remain in place. For input split across chunks, keep the prefix,
append enough bytes in caller storage and retry the read at the same offset.
