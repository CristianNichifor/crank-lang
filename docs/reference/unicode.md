# Unicode normalization and case mapping

`core:unicode` uses Unicode 16.0.0 (`unicode.VERSION`) on every backend.
It needs no host service, allocator or locale setting. Pass one complete
UTF-8 string to each call. If the bytes arrive in chunks, retain them
until the logical string ends. Even a split between valid scalars can
change composition, combining mark order or Greek final sigma.

```crk test
import "core:unicode"

test "fold a key into caller storage" {
    mut work = [7]u32 { repeat 0 }
    mut out = [7]u8 { repeat 0 }
    let kind = unicode.Transform.Fold
    let size = try unicode.measure(kind, "Straße", mut work[0..])
    assert_equal(size, 7)
    let n = try unicode.transform(kind, "Straße", mut work[0..], mut out[0..])
    assert(view(out)[0..n] == view("strasse"))
}
```

| `Transform` | Operation | Safe scratch slots per input scalar |
| --- | --- | ---: |
| `NFD`, `NFC` | Canonical decomposition and ordering, with recomposition for NFC | 4 |
| `NFKD`, `NFKC` | Compatibility decomposition and ordering, with recomposition for NFKC | 18 |
| `Lower`, `Upper`, `Fold` | Full default lowercase, uppercase or case folding | 3 |

Scratch holds one `u32` per decomposed or case-mapped scalar, including
expansions before recomposition. The table gives conservative upper bounds.
Input byte count also bounds input scalar count. Check multiplication
for overflow when sizing storage. Ordering uses stable insertion, so a
long run of combining marks can take quadratic time. Bound input length
when processing untrusted strings.

`measure` returns the exact UTF-8 output length in bytes. `transform`
returns the number of bytes written, without a terminator. Either call
can overwrite scratch and fails with `InvalidUtf8` for malformed or
incomplete input, `ScratchFull` for insufficient workspace or `NoRoom`
if the byte count exceeds its limit. Validation runs first. Output
stays unchanged on failure.

Case operations preserve the distinction between canonically equivalent
spellings unless the mapping itself removes it. Apply normalization
separately as needed. Lowercase considers surrounding cased characters
for final sigma. Folding uses the default non-Turkic mappings.

The [generator](../../tools/gen_unicode.py) derives the bundled tables
from CPython 3.14's Unicode database. Run
`python3 tools/gen_unicode.py --check` to verify them. See the
[Unicode license](../../LICENSE-UNICODE).
