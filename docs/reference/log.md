# Structured logging in caller storage

Use `core:log` to encode one UTF-8 JSON object and its terminating LF.
The caller supplies the output slice and decides where to send the bytes.
Encoding uses no heap, clock or host capabilities. The four levels are
`Debug`, `Info`, `Warn` and `Error`, rendered in lowercase.

```crk test
import "core:log"
import "core:json"

test "log a completed job" {
    let fields = [1]json.Member {
        json.Member {
            key: json.Span { start: 0, end: 3 },
            value: json.Span { start: 3, end: 5 }
        }
    }
    mut out = [96]u8 { repeat 0 }
    let n = try log.write(log.Level.Info, "done", "job42", fields, mut out)
    assert(out[0..n] == "{\"level\":\"info\",\"message\":\"done\",\"fields\":{\"job\":\"42\"}}\n")
}
```

For a message alone, use `log.line(log.Level.Info, "done", mut out)`.
It emits an empty `fields` object. For named fields, supply zero-based,
end-exclusive byte ranges into a shared input slice. Keys and values are
strings. The writer preserves order and duplicate keys. Use unique keys
when readers expect a dictionary. Quotes, backslashes and control bytes
are escaped even inside field names, so input cannot insert a new record.

## Recovery

Both functions return the byte count including LF. On `json.Error.NoRoom`
retry with a larger slice. Correct invalid UTF-8 or out-of-range field
spans before retrying. Any encoding failure leaves the entire output
unchanged. Send only the successful prefix. If a sink reports a short
write, retain the buffer and resume with the remaining suffix before
encoding another record. An accepted prefix cannot be rolled back.

See the [boundary tests](../../tests/pass/log.crk) and the
[streaming JSON Lines reader](json-children.md#reading-json-lines-in-bounded-space).
