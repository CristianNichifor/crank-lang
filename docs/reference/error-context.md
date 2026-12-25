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

## Carrying the place in the error

A parser of your own can put a small place into the error itself. Then no
caller needs a record, and a `fail` without the place does not compile:

```crk test
enum Word { Colon, Comma }
error Refusal {
    Expected { token: u32, wanted: Word } = "unexpected text",
    TooDeep = "nesting is too deep",
}

fn expect(found: u8, wanted: Word, token: u32) -> Refusal!void {
    if found == ':' { return }
    fail Refusal.Expected { token, wanted }
}

fn main() {
    expect('x', Word.Colon, 7) catch |why| {
        match why {
            Refusal.Expected { token, wanted } { print(error_message(why), "at", token, "wanted", wanted) }
            Refusal.TooDeep { print(error_message(why)) }
        }
    }
}
```

```text
unexpected text at 7 wanted Word.Colon
```

The fields are integers, floats, `bool` or enums without payload, at most 8
bytes for a variant. `usize` counts as 8, so a position beside another field is
a `u32`. `try` and `include` carry the data along. Use the caller-owned record
above for more, such as a line and a column of 64 bits each or a list of
mistakes. SPEC.md, "Errors that carry data", has the rules.

### Which element of a list failed

A name is text and cannot go into an error. When it is an element of a list
that the caller has, carry its index with the cause instead. No `mut`
parameter has to record how far the callee came, and nothing is borrowed or
allocated:

```crk test
error Cause { Empty = "empty value", TooLong = "value too long" }
error BadWord { At { at: u32, why: Cause } }

fn width(word: []u8) -> Cause!usize {
    if word.len == 0 { fail Cause.Empty }
    if word.len > 8 { fail Cause.TooLong }
    return word.len
}

fn total(words: []str) -> BadWord!usize {
    mut result: usize = 0
    for at in 0..words.len {
        result += width(view(words[at])) catch |why| fail BadWord.At { at: at as u32, why }
    }
    return result
}

fn main() {
    let words = [3]str { "one", "two", "seventeen" }
    let sum = total(words) catch |bad| {
        match bad {
            BadWord.At { at, why } {
                print(words[at as usize], error_message(why))
                return
            }
        }
    }
    print(sum)
}
```

```text
seventeen value too long
```

`BadWord` has this one variant and no other error enum includes it, so a caller
cannot pass it on with `try`: it has to say which element that was, or `fail`
with the cause alone. For the latter its error enum includes `Cause`.
[The build tool](../../applications/build_tool/main.crk) names the file that
it cannot read this way.

## Locating errors in a configuration file

Use [the configuration validator](../../examples/config-location.crk) when
the input comes from standard input. It reports the duplicate key in
[malformed.cfg](../../examples/config/malformed.cfg) after the input buffer
has been released.

```sh
./crank run examples/config-location.crk <examples/config/malformed.cfg
```

```text
line 4 column 1 offset 41 duplicate key
```

`config_detail.parse(mut allocator, input, mut place)` uses the
[configuration grammar](../reports/config-format.md) and returns the same
owned entries in source order. The caller supplies a
`config_detail.Location`. On a format error it records the zero-based
byte offset and one-based line and byte column. Each LF starts a line,
including the LF of CRLF. A tab counts as one byte. An error at the end of
a line can point just beyond the final byte of content.

| Error | Position |
| --- | --- |
| `InvalidUtf8` | First byte of the first invalid or incomplete sequence, even if a syntax error appears earlier |
| `Syntax` | Start of the syntax diagnostic from `config.parse` |
| `InvalidEscape` | Backslash of the invalid escape |
| `DuplicateKey` | First byte of the repeated key |

Successful parsing and `OutOfMemory` leave the record untouched. Create a
fresh `config_detail.location()` before each independent load if line zero
will signal a failure without a location. Computing a position rereads the
prefix only on format errors. Invalid UTF-8 also requires a scan to find
the invalid sequence because the original diagnostic covers the whole file.

```crk test
import "core:config_detail"

test "find a duplicate key across sections" {
    mut heap = system_allocator()
    mut place = config_detail.location()
    let data = "[db]\nport=\"1\"\n[db]\n  port=\"2\""
    config_detail.parse(mut heap, view(data), mut place) catch |why| {
        assert(why == config_detail.Error.DuplicateKey)
        assert_equal(place.line, 4)
        assert_equal(place.column, 3)
        return
    }
    assert(false)
}
```

## Recording propagation sites

Use `core:error_context` when several layers need to explain how a typed
error reached a caller. The caller supplies an array of frames. Each
handler chooses a label and records the error before rethrowing it.
`fail why` keeps the declared error conversion rules. Ordinary `try` leaves
the trace untouched.

```crk test
import "base:source"
import "core:error_context" as ctx

error Port { Missing = "missing port" }

fn port() -> Port!u16 {
    fail Port.Missing
}

fn read_port(trace: mut ctx.Trace) -> Port!u16 {
    let n = port() catch |why| {
        ctx.record(mut trace, "read port", source.location(), error_name(why))
        fail why
    }
    return n
}

test "keep the innermost site" {
    let blank = ctx.empty()
    mut slots = [2]ctx.Frame { repeat blank }
    mut trace = ctx.start(mut slots[0..])
    assert_equal(read_port(mut trace) catch 0, 0)
    assert_equal(ctx.count(mut trace), 1)
    let site = ctx.at(mut trace, 0)
    assert_equal(site.operation, "read port")
    assert_equal(site.cause, "Port.Missing")
    assert(!ctx.truncated(mut trace))
}
```

`source.location()` becomes a static `str` of the form
`filename.crk:line:column` at the word `location`. The filename is the
basename alone. Both coordinates start at one, and columns count Unicode
code points. A generic function records the position in its definition.
A location identifies the recording expression. To distinguish modules
with the same basename, include the module name in the operation label.

`ctx.start` exclusively borrows the supplied slice. Frames contain three
immutable strings, with no allocation or formatting at runtime. Read
frames in insertion order using indices below `ctx.count`. An invalid
index traps. Extra frames set `ctx.truncated` and leave existing entries
intact, including when capacity is zero. Call `ctx.reset` between unrelated
operations to clear the count and truncation flag. Reset leaves the bytes
in the underlying slots unchanged.

See the [propagation example](../../tests/pass/error-trace.crk) for two
handlers that preserve an included error and record both names.
