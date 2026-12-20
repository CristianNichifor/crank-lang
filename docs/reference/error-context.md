# Reporting a bad decimal field

Use a typed error to decide how to recover and a caller-owned record to say
where parsing stopped. [The port validator](../../examples/error-context.crk)
accepts one port per line. Its second line contains `80x`, so it prints

```text
2:3: bad character (byte 120)
```

The column counts bytes from one. The final number is the unsigned byte
value, safe to display even when the input contains control bytes.

## The parser contract

`parse.unsigned_decimal(text, limit, mut detail)` returns `parse.Error!u64`.
It accepts decimal digits with an optional leading sign and a value from
zero through `limit`, inclusive. Leading zeroes and negative zero are valid.
Success leaves every field of `parse.DecimalDetail` untouched. Read the
record only when handling an error from that call.

| Error | Zero-based `offset` in the supplied text |
| --- | --- |
| `Empty` | 0, at the end |
| `BadCharacter` | First non-digit after the optional sign, or the end for a lone sign |
| `OutOfRange` | Minus sign for a negative value, otherwise the first digit that puts the prefix over the limit |

A bad character wins even after overflow. For example, `999x` with limit
255 points to `x`. When `at_end` is true, `offset == text.len` and `found`
is zero. Otherwise `found` is the byte at `offset`, which can itself be
zero. All three fields are copied values. The caller can reuse the input
storage before reporting the error.

```crk test
import "core:parse"

fn read_port(text: []u8, detail: mut parse.DecimalDetail) -> parse.Error!u16 {
    return (try parse.unsigned_decimal(text, 65535, mut detail)) as u16
}

fn main() {
    mut detail = parse.DecimalDetail { offset: 0, found: 0, at_end: false }
    let port = read_port("65536", mut detail) catch |why| {
        print(error_message(why), "at offset", detail.offset)
        return
    }
    print(port)
}
```

```text
value out of range at offset 4
```

## Adding a line and rendering a message

In the validator, `port` propagates a parse failure with `try` into
`PortError`, which includes `parse.Error`. It also rejects port zero and
writes its own detail for that case. The loop in `validate` catches the
error, adds the line number and uses `fail why` to preserve the code.
The application chooses when to call `describe` and how much space to
give it. If the buffer fills, the caller can retry with a larger buffer
using the same error and location. Only use the output length on success.

The parser uses the same unsigned conversion as `parse.value` and revisits
input only on failure. No parser allocation, message formatting, hidden
error chain or source stack is involved. Programs needing only the type's
own bounds and a code can continue to call `parse.value`.
