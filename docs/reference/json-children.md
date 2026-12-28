# Iterating JSON objects and arrays

Use `json.children` to check the complete input before processing its
immediate children. Bind the view to a name first. The same view can be
used in multiple loops. A loop scans forward with a fixed-size cursor,
so visiting every element takes linear time and no heap allocation.

```crk test
import "core:json"
import "core:json_number"

test "sum repeated fields in an object" {
    let entries = try json.children("{\"n\":1,\"skip\":false,\"n\":2}")
    mut sum: u64 = 0
    for entry in entries {
        if entry.key != "\"n\"" { continue }
        sum += try json_number.read_u64(entry.value.raw)
    }
    assert_equal(sum, 3)
}
```

A key comparison like this one checks the original quoted spelling.
For example, `"\u006e"` is an escaped
spelling of `"n"`. Use `json.decode_string` to compare decoded keys in a
caller-provided byte slice, or `json.lookup` to find the first matching
decoded name.

For an array, `entry.key` is empty. The raw view of an immediate child
includes any nested container delimiters and internal whitespace. To walk
a nested container, bind `try json.children(entry.value.raw)` to a new name.
Keep the source bytes alive and unchanged while using any borrowed view.

Call `json.container_kind(entries)` to distinguish arrays from objects even
when they have no children. The [JSON Lines example](../../examples/json-lines.crk)
splits a batch of sensor readings into lines, checks that each nonempty line
contains an array and counts the readings at or above a threshold.

The [count workload](../../benchmarks/json-children/main.crk) walks a
validated object repeatedly. Each round sums nine bytes of quoted keys
and ten bytes of values, including both occurrences of a duplicate key.

```sh
./crank test benchmarks/json-children/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/json-children/main.crk --function verify --rounds 0 64 --engine direct
```

## Selecting a nested value

Use `json.pointer` to descend through objects and arrays. In this example
the first key is `a/b`, the array index is 1 and the final key is `~`.

```crk test
import "core:json"
import "core:option"

test "keep the selected number's spelling" {
    let document = view("{\"a/b\":[0,{\"~\":1.20e3}]}")
    match try json.pointer(document, "/a~1b/1/~0") {
        option.Option.Some(value) { assert(value.raw == "1.20e3") }
        option.Option.None { assert(false) }
    }
}
```

| Pointer | Selection |
| --- | --- |
| `""` | Whole document without surrounding whitespace |
| `"/"` | Empty key in the root object |
| `"/~01"` | Key `~1`, since each escape is decoded once |
| `"/01"` | Key `01` in an object, or no match in an array |

Pass a UTF-8 string directly. URI fragments starting with `#` are rejected.
Use `json.validate_pointer(path)` to check a query before reading records.
Even if the first step fails to match, a malformed escape later in the
pointer is an error. Missing steps yield `None`. A selected JSON null is
`Some` with kind `json.Kind.Null`. The first decoded duplicate key wins.

A lookup validates the entire document before walking the path. It skips
preceding siblings and descends iteratively, so work is linear in the
combined input and path length. It needs no allocation or token buffer.
Keep the document alive and unchanged while using the selected spelling.

## Reading JSON Lines in bounded space

Use `core:json_lines` when records arrive in chunks. The
[streaming sensor example](../../examples/json-lines-stream.crk) reads
512 bytes at a time from standard input and accepts lines up to 4096 bytes.
It prints the count only after validating the final line.

```crk test
import "core:json_lines"

test "pause after one record and resume on the same chunk" {
    mut scratch = [16]u8 { repeat 0 }
    mut reader = json_lines.new(mut scratch)
    let chunk = view("42\ntrue")
    let used = try json_lines.feed(mut reader, chunk, true, fn (value) {
            assert(value.raw == "42")
            return false
    })
    assert_equal(used, 3)
    let rest = try json_lines.feed(mut reader, chunk[used..], true, fn (value) {
            assert(value.raw == "true")
            return true
    })
    assert_equal(rest, 4)
}
```

- `new(mut scratch)` borrows the storage for the lifetime of the reader.
  The byte limit includes whitespace and the CR in CRLF. LF is excluded.
  The first excess byte fails with `LineTooLong`, even before a delimiter.
- Pass `false` as the third argument while more bytes may arrive. Pass
  `true` for the final chunk, which may be empty. This also processes a
  final record without a newline. A chunk can split a UTF-8 character,
  an escape, a number, or CRLF.
- Empty LF and CRLF lines are skipped. Other whitespace-only records fail.
  Each complete line goes through `json.parse` before the visitor receives
  its borrowed `json.Value`. Use the value only during the call. A record
  wholly inside a chunk is read directly. A fragmented record is copied
  into scratch and validated once complete.
- The visitor returns `json.Error!bool`. Returning `true` continues and
  `false` pauses after the current line, including its delimiter. The
  result of `feed` counts bytes consumed from this chunk. Pass any remaining
  bytes back with the same final flag. The suffix has yet to be checked.
- Parsing and visitor errors propagate through `json_lines.Error`.
  Discard the reader after failure. Earlier visitor effects remain visible,
  so defer publishing a report until the whole stream succeeds.
