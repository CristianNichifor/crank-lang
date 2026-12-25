# Writing text with format.write

`format.write` writes a line of text with one call. Import `core:format`, name the
target with `mut`, and give one value for each `{}`:

```crk test
import "base:mem"
import "core:format"

type Point { x: i32, y: i32 }

impl format.Describe for Point from fields

fn report(out: mut Buffer(u8), file: str, line: usize) -> mem.Error!void {
    try format.write(mut out, "{}:{}: {{{}}}\n", file, line, 0.5)
}

test "lines in a buffer" {
    mut heap = system_allocator()
    mut out = try buffer.reserve(u8, mut heap, 64)
    try report(mut out, "main.crk", 7)
    try format.write(mut out, "at {}", Point { x: 2, y: -7 })
    assert_equal(out, "main.crk:7: {0.5}\nat Point { x: 2, y: -7 }")
}
```

The target is a `Buffer(u8)`, which grows in its own allocator, or a `format.Writer`
over storage of the caller, which never grows:

```crk test
import "core:format"

fn row(room: mut []u8, name: str, count: u32) -> format.Error!usize {
    mut out = format.Writer { out: room, used: 0 }
    try format.write(mut out, "{} {}", name, count)
    return out.used
}

test "a full writer keeps the pieces that fit" {
    mut room = [8]u8 { repeat 0 }
    let used = try row(mut room, "apples", 7)
    assert_equal(room[0..used], "apples 7")
    let short = row(mut room[0..7], "apples", 7) catch |why| {
        assert(why == format.Error.NoRoom)
        return
    }
    assert(false)
}
```

## What `{}` writes

| Value | Text |
| --- | --- |
| integers | decimal; a `u8` is a number too, so `'a'` is `97` |
| `f32`, `f64` | the shortest form that reads back the same, as `print` writes it |
| `bool` | `true` or `false` |
| `str`, `[]u8`, `[N]u8`, `Buffer(u8)`, `text.Text` | the bytes, without quotes |
| a type with `format.Describe` | what its [`describe`](derived-describe.md) writes |

Write `error_message(e)` for an error. In a generic function a value of a type parameter
needs `where T: format.Describe` and is written by `describe`, also when `T` is `str`,
whose description has quotes. `{{` and `}}` write one brace. There are no widths: use
`format.padded_text`, `format.padded_u64` and `format.padded_i64` for columns.

## Errors when compiling

| Code | Meaning |
| --- | --- |
| E340 | the format is not a string literal; a text known later is an argument: `format.write(mut out, "{}", text)` |
| E341 | there are more placeholders than values, or fewer |
| E342 | a brace that is no `{}`, `{{` or `}}` |
| E343 | `{}` cannot write this type |

E341 and E342 point into the string.

## Order, failure and cost

The arguments are evaluated once, from left to right, before anything is written. A
failure among them leaves the target alone. They are borrowed like those of any call, so
a view of the target cannot be one of them.

Each text between placeholders and each value is a piece, and the pieces are written in
order. When one fails, the target holds the pieces before it and nothing of the failed
one. The exception is a `describe` that writes into a `Writer` and fails halfway: its
first part stays there, as after a direct call. To take a line back, keep the length
from before the call: `buffer.truncate(mut out, start)`, or `out.used = start`.

| Target | The call fails with |
| --- | --- |
| `format.Writer` | `format.Error` |
| `Buffer(u8)` | `mem.Error` |
| `Buffer(u8)`, with a value written by `describe` | `format.AppendError` |

`try format.write(...)` as a statement becomes the calls that a person would write, such
as `buffer.append`, `format.append_u64` and `format.text`. In another place, as in
`return format.write(...)` or before `catch`, or with an argument such as a slice, those
calls stand in a function of their own that the backends expand. Nothing is parsed when
the program runs, and nothing is allocated but the growth of the buffer.
