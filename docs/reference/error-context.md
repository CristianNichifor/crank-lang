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

## Signed fields

`parse.signed_decimal(text, lower, upper, mut detail)` returns
`parse.Error!i64`. Both bounds are inclusive. It accepts the same signs,
leading zeroes and negative zero as `parse.value(i64, text)`. Success leaves
the record untouched. Empty input and bad characters have the same locations
and precedence as in the unsigned parser.

For a well-formed number outside the interval, `OutOfRange` points to

- Byte zero if the sign rules out the interval, including an implicit plus.
- The first digit that puts the magnitude past the bound for that sign.
  For example, `-1290` with lower bound −128 points to `9`.
- The end if the magnitude falls short, as in `-2` for −50 through −10.

Reversed bounds define an empty interval. Every well-formed number then
fails at the end of the field.

```crk test
import "core:parse"

test "temperature below the sensor minimum" {
    mut detail = parse.DecimalDetail { offset: 0, found: 0, at_end: false }
    assert_equal(parse.signed_decimal("-410", -40, 125, mut detail) catch 0, 0)
    assert_equal(detail.offset, 2)
    assert_equal(detail.found, '1')
}
```

## Adding a line and rendering a message

In the validator, `port` propagates a parse failure with `try` into
`PortError`, which includes `parse.Error`. It also rejects port zero and
writes its own detail for that case. The loop in `validate` catches the
error, adds the line number and uses `fail why` to preserve the code.
The application chooses when to call `describe` and how much space to
give it. If the buffer fills, the caller can retry with a larger buffer
using the same error and location. Only use the output length on success.

Both parsers reuse the integer conversions in `parse.value` and revisit
input only on failure. No parser allocation, message formatting, hidden
error chain or source stack is involved. Programs needing only the type's
own bounds and a code can continue to call `parse.value`.
