# Describing records and enums

Import `core:format` and opt in where the type is declared. Each
description writes to caller scratch and propagates the first writer error.

```crk test
import "core:format"

type Point { x: i32, y: i32 }
enum Event { Stop, At(Point) }

impl format.Describe for Point from fields
impl format.Describe for Event from fields

fn render(item: ref Event, scratch: mut []u8) -> format.Error!usize {
    mut writer = format.Writer { out: scratch, used: 0 }
    try format.Describe.describe(item, mut writer)
    return writer.used
}

test "render an event" {
    mut scratch = [64]u8 { repeat 0 }
    let item = Event.At(Point { x: 2, y: -7 })
    let used = try render(item, mut scratch)
    let expected = view("Event.At(Point { x: 2, y: -7 })")
    assert_equal(used, expected.len)
    for i in 0..used { assert_equal(scratch[i], expected[i]) }
}
```

`format.append` writes a description of any length to the end of a `Buffer(u8)`, so
that nobody has to size a scratch:

```crk test
import "core:format"

type Point { x: i32, y: i32 }

impl format.Describe for Point from fields

test "append a description" {
    mut heap = system_allocator()
    mut line = try buffer.reserve(u8, mut heap, 0)
    try buffer.append(mut line, "at ")
    try format.append(mut line, Point { x: 2, y: -7 })
    assert_equal(line, "at Point { x: 2, y: -7 }")
}
```

[`format.write`](format-write.md) puts text and descriptions into one call.

`format.append` calls `describe` again with more room as long as that fails with `NoRoom`, so a
handwritten method must pass the error on and do nothing but write. A `NoRoom` of its
own, from a scratch that is too small, ends as `OutOfMemory` once the buffer can grow no more.

Records visit their fields in declaration order. An empty record prints
`Empty { }`. Enums render only the active variant. A unit case renders
as `Event.Stop`. A named payload uses braces as in `Event.At { x: 2, y: -7 }`.
Derivation includes private fields, so use a handwritten implementation
when a field must be omitted.

The bundled implementations cover booleans, integers and strings.
Strings retain UTF-8 and quote their contents. Quotes, backslashes,
line feeds, carriage returns, tabs and zero bytes use short escapes.
Other ASCII control bytes and DEL use two uppercase hexadecimal digits
after `\x`. The generated code and bundled methods allocate no heap storage.
A failed description may leave an accepted prefix in the writer.
Each individual failed write leaves its own bytes unwritten.

For a generic record, constrain the fields that need descriptions with
`where T: format.Describe`. The compiler reports E223 at a field or
payload missing the implementation. Generic enums require a handwritten
method. See the [complete cases](../../tests/pass/traits-derived-describe.crk).
