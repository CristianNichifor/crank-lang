# Owned byte building

`ByteBuilder` is an opaque move-only byte builder. It owns backing storage, an initialized length and a logical capacity. Only the initialized prefix may become readable bytes; spare capacity is never exposed. The existing `Buffer(u8)` representation is unchanged.

Import operations from [core.byte_builder](../../core/byte_builder.crk):

| Operation | Contract |
| --- | --- |
| `new(mut a) -> mem.Error!ByteBuilder` | Empty. On the system heap it allocates nothing; in an arena it takes a 16-byte header. |
| `with_capacity(mut a, n) -> mem.Error!ByteBuilder` | Exact logical reservation in `a`, initially empty. Zero is as `new`. |
| `reserve(mut buf, additional) -> mem.Error!void` | Ensure room beyond current length without changing length. |
| `append_byte(mut buf, value) -> mem.Error!void` | Append one byte. |
| `append_slice(mut buf, source) -> mem.Error!void` | Append an independent read-only byte slice. |
| `clear(mut buf)` | Set length to zero and retain backing. |
| `into_bytes(move buf) -> Buffer(u8)` | Consume the builder without a fallible shrink or copy. |
| `len(mut buf)`, `capacity(mut buf)` | Read observations using the existing mutable-parameter ABI. |

Raw `byte_builder.len(value)` and `byte_builder.capacity(value)` are non-consuming read-only observations, also usable on supported scoped aliases and temporaries. ByteBuilder has no public fields, indexing, direct views, printing or equality. It is not admitted as a generic Type argument or Buffer element in this slice. Ordinary aggregate fields, error results and moves retain the existing typed owner cleanup rules. Freestanding builds reject it; public export ABI remains scalar-only.

## Growth and failure

Reserve and append check `additional > 64 MiB - len` before addition or address narrowing. Within capacity they allocate no new backing. Growth starts at `max(8, needed)` from zero and otherwise uses guarded doubling, at least the required length. A failed larger allocation retries the exact minimum once only when distinct. Repeated exact fallback can cause quadratic relocation; pre-reserve known sizes. The allocator may retain a larger physical block than the logical capacity.

An append captures the exclusive destination before evaluating its source once. Empty sources still evaluate and obey the same alias checks. Source storage stays live through growth and copying. Overlapping/transitive roots are rejected, including a sibling field under the same conservatively tracked root. There is no self-append or runtime alias bypass. On allocation failure, the destination's initialized bytes, logical length, capacity and owners remain unchanged, and the independent source remains valid. Clear does not promise to erase old byte contents; it makes them unreadable through the initialized prefix.

Nonempty finish transfers the original backing without copying, even when capacity exceeds length. The resulting Buffer exposes only the initialized prefix for length, indexing, iteration, slicing and clone. Finishing a reserved-empty default-domain builder releases its slab once and returns canonical empty Buffer storage. Arena-backed builders retain their original carve even when empty; see [arena collections](arena-collections.md). The consumed builder is disarmed; ordinary cleanup releases the resulting owner once.

## Binary example

[byte-builder-join](../../examples/byte-builder-join.crk) reads chunks encoded as a one-byte length followed by that many arbitrary payload bytes. It appends each complete payload and a line feed, builds the whole result before writing stdout, then checks final live allocations. Input `03 41 00 ff 00 01 42` produces output bytes `41 00 ff 0a 0a 42 0a`; empty input produces empty output, both with exit 0. Input `01 41 03 42` produces only `truncated chunk\n` and exits 1.

```sh
python3 -c 'import sys; sys.stdout.buffer.write(bytes.fromhex("03 41 00 ff 00 01 42"))' > /tmp/byte-builder-chunks.bin
./crank run examples/byte-builder-join.crk < /tmp/byte-builder-chunks.bin
```

This is binary storage, not UTF-8 validation or an owned text type. Those remain separate work.
