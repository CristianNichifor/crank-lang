# Load and store vectors at any element offset

Use `core:simd_slice` with [`base:simd`](../../SPEC.md#explicit-simd) when a
vector starts partway through a slice. An offset counts elements. For
example, offset 1 skips one `u32` in a `[]u32`. The start needs only the
ordinary alignment of an element, even for a 256-bit vector.

- `try simd_slice.load(T, N, data, offset)` copies N elements into a
  `simd.Vector(T, N)`. Lane zero takes `data[offset]`.
- `try simd_slice.store(mut out, offset, value)` writes the lanes in
  order. A mutable slice and a vector determine T and N. For a fixed
  array, use `simd_slice.store(T, N, mut out, offset, value)` or pass
  `mut out[0..]` to infer both arguments.

Both operations check the full range before accessing any lane. They
return `simd_slice.Error.OutOfRange` if the offset exceeds the length
or fewer than N elements remain. A failed store leaves the whole
destination unchanged. These helpers use fixed arrays and ordinary
Crank loops. They need no heap allocator and promise no particular
machine instruction.

## Process full vectors and a scalar tail

The same loop can update four or eight counters per vector. It keeps
`at` within the slice and compares the remaining length with N before
adding N. The final scalar loop handles any remainder, including a
slice shorter than one vector. Both paths wrap at the same integer limit.

```crk test
import "base:simd"
import "core:simd_slice"

fn bump(comptime N: usize, counters: mut []u32) -> simd_slice.Error!void {
    let ones = simd.splat(u32, N, 1)
    mut at: usize = 0
    while counters.len - at >= N {
        let block = try simd_slice.load(u32, N, counters, at)
        try simd_slice.store(mut counters, at, simd.wrapping_add(block, ones))
        at += N
    }
    while at < counters.len {
        counters[at] = int.wrapping_add(counters[at], 1)
        at += 1
    }
}

test "128-bit and 256-bit blocks leave the same tail" {
    mut narrow = [11]u32 { repeat 7 }
    narrow[1] = 4294967295
    narrow[9] = 4294967295
    mut wide = narrow
    try bump(4, mut narrow[1..10])
    try bump(8, mut wide[1..10])
    assert_equal(narrow, [11]u32 { 7, 0, 8, 8, 8, 8, 8, 8, 8, 0, 7 })
    assert_equal(wide, narrow)
    try bump(8, mut wide[0..0])
    try bump(4, mut wide[0..1])
    assert_equal(wide[0], 8)
}
```
