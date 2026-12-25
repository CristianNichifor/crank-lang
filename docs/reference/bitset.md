# Fixed-capacity bitsets

Use `core:bitset` for a set of indices from zero up to an exclusive upper
bound. For example, a 70-seat room needs two 64-bit words. Find occupied
seats in ascending order by starting each search one past the previous hit.

```crk test
import "core:bitset"
import "core:option"

test "occupied seats" {
    mut heap = system_allocator()
    mut occupied = try bitset.new(mut heap, 70)
    assert(try bitset.set(mut occupied, 69))
    assert(try bitset.set(mut occupied, 4))
    assert(bitset.contains(ref occupied, 4))
    mut start: usize = 0
    mut seen: usize = 0
    while start < bitset.capacity(ref occupied) {
        match bitset.next_present(ref occupied, start) {
            option.Option.None { break }
            option.Option.Some(index) {
                seen += 1
                start = index + 1
            }
        }
    }
    assert_equal(seen, 2)
    assert(try bitset.clear(mut occupied, 4))
    assert_equal(bitset.len(ref occupied), 1)
}
```

`new(mut allocator, bits)` returns an empty `BitSet` owning a buffer of
`ceil(bits / 64)` words or fails with `mem.Error.OutOfMemory`. Zero capacity
is valid. The capacity stays fixed. All later operations use that storage
without allocating.

| Operation | Behavior |
| --- | --- |
| `capacity(ref s)` | Number of addressable bits. |
| `contains(ref s, i)` | True for a present bit. Out-of-range indices return false. |
| `set(mut s, i)`, `clear(mut s, i)` | True if membership changed. Out-of-range writes fail with `bitset.Error.IndexOutOfRange` and leave the set unchanged. |
| `len(ref s)` | Number of present bits, counted word by word. `capacity` is the number of indices. |
| `next_present(ref s, start)` | First present index at or above `start`, or `option.Option.None` at exhaustion. Each call observes current membership. |
| `complement(mut s)` | Flip all addressable bits. Padding stays clear. |

The binary operations take `(mut dst, ref src)`. They change only `dst`.
Different bit capacities fail with `bitset.Error.DifferentCapacity` before
any write, even if both sets have the same number of words.

- `union_into` keeps indices in either set.
- `intersect_into` keeps indices in both sets.
- `difference_into` removes source indices from the destination.
- `symmetric_difference_into` keeps indices in exactly one set.

Individual reads and writes take constant time. Counting, complement and
binary operations scan the words. An ascending traversal skips empty
words and takes time proportional to the word count plus the hits.
