# core.text

`core.text.Text` owns bytes that are valid UTF-8. Its only field is private to
the module and every constructor validates, so importing code cannot build or
reach a `Text` that bypasses validation (E206 on field access or a literal).
Validity is checked by [`core.utf8.validate`](UTF8.md); empty input, NUL, the
BOM and noncharacters are valid and failures are exactly `invalid UTF-8`.

| Function | Contract |
| --- | --- |
| `from_bytes(bytes: Buffer(u8)) -> !Text` | Validates the consumed buffer, then moves it in. On failure the buffer is dropped once. |
| `from_slice(source: []u8) -> !Text` | Validates before allocating, then copies. A failed validation allocates nothing; allocation failure is `allocation failed`. |
| `len(text: mut Text) -> usize` | Byte length. |
| `byte_at(text: mut Text, index: usize) -> !u8` | The byte, or the recoverable error `index out of range`. |
| `eq_slice(text: mut Text, other: []u8) -> bool` | Byte equality with any slice; `other` need not be UTF-8. |
| `into_bytes(text: Text) -> Buffer(u8)` | Consumes the text and returns its buffer by atomic record destructuring. |

Readers take `mut Text`, so call them as `len(mut t)`. A `mut` borrow is exclusive
and does not move the text. There is no returned view, mutation, append or
normalization: an owner-backed slice cannot be returned from a `Text` parameter
under the current origin rules, and a writable escape would let callers break
the invariant. Text is an ordinary owner and drops at its last use.

[Example](../examples/text-validate.uni) prints, identically on the interpreter,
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
exist so library tables (see [MAP.md](MAP.md)) can hash keys they cannot read.
They fold the bytes with `h = (h * 31 + byte) % 1000000007` from `h = 7`. Because
`h` stays below 1000000007, the largest intermediate value is 31000000441, far
below 2^64, so checked arithmetic never traps. A `Text` and an equal byte slice
hash alike. The result is **unstable**: no compatibility, distribution, ordering
or security guarantee, not part of any ABI or serialization format; do not
persist it or use it against adversarial input.
