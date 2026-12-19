# Writing JSON containers from UTF-8 strings

Use `json.write_string_array` and `json.write_string_object` when the
source holds raw UTF-8 text. The functions escape each selected span
directly into the caller's output slice. No intermediate buffer or
allocator is needed.

```crk test
import "core:json"

test "keep a token as text" {
    let source = "enabledfalse"
    let key = json.Span { start: 0, end: 7 }
    let value = json.Span { start: 7, end: 12 }
    let fields = [1]json.Member { json.Member { key, value } }
    mut out = [32]u8 { repeat 0 }
    let n = try json.write_string_object(view(source), fields, mut out)
    assert(out[0..n] == "{\"enabled\":\"false\"}")
    let m = try json.write_string_array(view(source), [2]json.Span { key, value }, mut out)
    assert(out[0..m] == "[\"enabled\",\"false\"]")
}
```

A span uses byte offsets and excludes its end. Splitting a multibyte
character fails with `InvalidUtf8`. Reversed and out-of-bounds spans
fail with `InvalidSyntax`. The writers check capacity including quotes,
separators and escapes before storing any bytes. On `NoRoom` the caller
can retry with a larger output slice.

When allocating output, use `json.string_size`, `json.string_array_size`
or `json.string_object_size` with the maximum permitted byte count in place
of the output slice. These calls validate the input and return the exact
size or fail with the same error as the writer. This trades an additional
scan for a smaller reservation. The writer validates its inputs again.

```crk test
import "core:json"

test "reserve the exact escaped length within a budget" {
    let source = "keyline\n"
    let fields = [1]json.Member { json.Member {
        key: json.Span { start: 0, end: 3 },
        value: json.Span { start: 3, end: 8 }
    } }
    let size = try json.string_object_size(view(source), fields, 24)
    mut heap = system_allocator()
    mut out = try buffer.fill(mut heap, size, 0 as u8)
    assert_equal(try json.write_string_object(view(source), fields, mut out), size)
    assert(view(out) == "{\"key\":\"line\\u000a\"}")
}
```

For a boolean, number, null or nested container, use `json.write_array`
or `json.write_object` with complete JSON spellings. Those functions
also require quoted object keys.

The [count workload](../../benchmarks/json-string-containers/main.crk)
alternates a newline and an ASCII letter as the value. The newline is
escaped as `\u000a`, so each pair produces 23 bytes.

```sh
./crank test benchmarks/json-string-containers/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/json-string-containers/main.crk --function verify --rounds 0 64 --engine direct
```
