# Extended grapheme boundaries

`core:grapheme` implements the default extended grapheme cluster rules of
[Unicode 16.0.0, UAX #29](https://www.unicode.org/reports/tr29/tr29-45.html).
Offsets count UTF-8 bytes in the original input. No normalization, locale
tailoring or allocation occurs during iteration.

`grapheme.of` borrows a validated `text.Text`. The iterator yields each
cluster's start once and yields nothing for empty text. Use the next start
or `text.len` as the exclusive end.

```crk test
import "core:grapheme"
import "core:text"

fn main() -> text.Error!void {
    mut heap = system_allocator()
    let value = try text.from_slice(mut heap, "á🇺🇸!")
    let starts = grapheme.of(value)
    for start in starts { print(start) }
}
```

```text
0
3
11
```

## Input in chunks

Create one `mut state = grapheme.stream()` per input. Feed each byte with
`try grapheme.push(mut state, byte)`, retaining state between chunks.
When it returns true, read `grapheme.offset(state)` immediately. It points
to the first byte of the scalar just completed, possibly in an earlier
chunk. Keep the original bytes separately if you need the cluster contents.
A cluster can contain arbitrarily many scalars.

Call `try grapheme.finish(state)` once at end of input for the exclusive
end offset (zero for empty input). Malformed sequences fail with
`utf8.Error.InvalidUtf8` during feeding or at finish for incomplete input.
Discard state after an error. Earlier offsets may already have been emitted.
The total byte count must fit in `usize`.

## Regenerate and verify

Place these files from the [Unicode 16.0.0 database](https://www.unicode.org/Public/16.0.0/ucd/)
in one directory, keeping just their filenames.

- `auxiliary/GraphemeBreakProperty.txt`
- `auxiliary/GraphemeBreakTest.txt`
- `DerivedCoreProperties.txt`
- `emoji/emoji-data.txt`

The generator checks SHA-256 digests, rewrites the packed range table and
optionally emits a test for all 1,093 cases. See the [Unicode license](../../LICENSE-UNICODE).

```sh
python3 tools/generate_grapheme.py /tmp/ucd /tmp/grapheme-test.crk
./crank test /tmp/grapheme-test.crk --backend native
```
