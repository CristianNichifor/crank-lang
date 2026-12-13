# core.text

`core.text.Text` owns bytes that are valid UTF-8. Its only field is private to
the module and every constructor validates, so importing code cannot build or
reach a `Text` that bypasses validation (E206 on field access or a literal).
Validity is checked by [`core.utf8.validate`](utf8.md); empty input, NUL, the
BOM and noncharacters are valid and failures are exactly `invalid UTF-8`.

| Function | Contract |
| --- | --- |
| `from_bytes(bytes: Buffer(u8)) -> utf8.Error!Text` | Validates the consumed buffer, then moves it in. On failure the buffer is dropped once. |
| `from_slice(source: []u8) -> text.Error!Text` | Validates before allocating, then copies. A failed validation allocates nothing; allocation failure is `allocation failed`. |
| `len(text: mut Text) -> usize` | Byte length. |
| `as_bytes(text: ref Text) -> []u8` | Shares the validated bytes without copying or transferring ownership. The returned read-only view pins the Text and its storage domain. |
| `byte_at(text: mut Text, index: usize) -> text.Error!u8` | The byte, or the recoverable error `index out of range`. |
| `eq_slice(text: mut Text, other: []u8) -> bool` | Byte equality with any slice; `other` need not be UTF-8. |
| `into_bytes(text: Text) -> Buffer(u8)` | Consumes the text and returns its buffer by atomic record destructuring. |

`copy_valid` and `copy_valid_in` copy a slice into a Text without validating it.
They are `pub(package) fn`: only bundled `core.*` modules can import them, and
Map, Set and `core.arena_text` call them only after validating the same slice,
so each key is validated once. User modules get E204.

The existing scalar readers take `mut Text`, so call them as `len(mut t)`. A
`mut` borrow is exclusive and does not move the text. `as_bytes(t)` takes a shared
`ref` parameter; several views may coexist. No writable escape is provided, so
the UTF-8 invariant remains intact. Text is an ordinary owner and drops after
its last use and the final use of every view that depends on it. Mutation,
append and normalization are not provided.

The view works for Text created through `core.arena_text` as well: that module
returns the same Text type. Its view keeps the Text's backing allocation and
Arena alive; resetting/destroying the Arena or transferring its dependent owner
while the view remains live is rejected. After the final view use, `into_bytes`
may consume the Text normally. A view of an empty Text is a successful empty
view, with no missing-value interpretation.

Helpers may forward these views, including from copyable-element fields of an
owning record:

```text
type Entry { bytes: Buffer(u8) }
fn payload(entry: ref Entry) -> []u8 { return entry.bytes.view() }
```

The compiler ties the result to the actual Entry and its storage domain. This
does not copy Entry or its Buffer and does not permit returning a view into a
consumed by-value owner, a local owner, a temporary, or mutable input. It also
does not enable slices whose elements themselves own storage, such as
`[]Entry`. See [readonly-views.crk](../../examples/readonly-views.crk), which prints
`readonly 42` after checking shared views, forwarding, Arena-backed Text and
zero live allocations after cleanup.

The same example uses `core.owned_list.len_readonly(T, list)` to inspect a List
of owning Entry values through a shared reference. It leaves the existing
`len(T, mut list)` API unchanged and does not create an owning-element slice.

[Example](../../examples/text-validate.crk) prints, identically on the interpreter,
native, Clang Wasm and direct Wasm:

```text
len 14 first 72 live 1
eq true false false
range error, live 1
slice rejected, live 1
bytes rejected, live 1
empty 0 true
from_bytes 2 75
round trip 14 0 live 1
```

The live count stays at the one buffer owned by `t` across every rejected
constructor and out-of-range read, then at the one returned buffer after
`into_bytes`. Validation and copying are byte loops; no performance claim is made.

## Internal hashing

`hash_unstable(text: mut Text) -> u64` and `hash_bytes_unstable(bytes: []u8) -> u64`
exist so library tables (see [docs/reference/map.md](map.md)) can hash keys they cannot read.
They use a seeded multiply-mix built on the wrapping `u64` intrinsics: a key
under eight bytes takes no loop (two four-byte `load_le` reads that may overlap for
four to seven bytes, the first, middle and last byte below that), a longer key takes
eight bytes per step with `load_le` and ends on its last eight bytes. The seed is a fixed default; a host-provided seed is a follow-up
([docs/design/keyed-hash.md](../design/keyed-hash.md)). A `Text` and an equal byte slice
hash alike. The result is **unstable**: no compatibility, distribution, ordering
or security guarantee, not part of any ABI or serialization format; do not
persist it or use it against adversarial input.
