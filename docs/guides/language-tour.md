# A tour of the language

This page shows the language in ten short steps. Each block is a whole program. CI runs
all of them on this page with `./crank test docs --docs`. Save one as `tour.crk` and run
`./crank test tour.crk` yourself.

[SPEC.md](../../SPEC.md) has the exact rules. The
[quick reference](../reference/agent-quick-reference.md) lists the forms that are often guessed wrong.

## 1. Values

`let` binds a value that does not change. `mut` binds one that does. A number literal
takes the type that is asked for; without one it is `i32`. Types never convert by
themselves: write `as`, which stops the program when the value does not fit.

```crk test
test "values" {
    let limit = 3
    mut total: u64 = 0
    for i in 0..limit { total += i as u64 }
    assert_equal(total, 3)

    let half: f64 = 0.5
    assert(float.sqrt(half * half) == 0.5)

    let table = [4]i32 { 1, 5, 2, 8 }
    assert_equal(table[1], 5)
}
```

`if`, `while`, `for` and `match` are statements and give no value. An index outside an
array, an overflow and a division by zero stop the program with a named trap.

## 2. Functions

A function names the type of each parameter and of its result. `pub` lets other files
import it. There are no methods: a call is `f(x)` or `module.f(x)`.

```crk test
pub fn clamp(value: i32, low: i32, high: i32) -> i32 {
    if value < low { return low }
    if value > high { return high }
    return value
}

test "functions" {
    assert_equal(clamp(12, 0, 10), 10)
    assert_equal(clamp(-1, 0, 10), 0)
}
```

## 3. Records

A record groups fields. `ref` lends a value to a function for reading, `mut` for
changing. The caller writes the word too, so a call shows what it may change.

```crk test
type Point { x: i32, y: i32 }

impl Equal for Point from fields

fn length(p: ref Point) -> f64 {
    return float.sqrt((p.x * p.x + p.y * p.y) as f64)
}

fn move_right(p: mut Point, by: i32) { p.x += by }

test "records" {
    mut p = Point { x: 0, y: 4 }
    move_right(mut p, 3)
    assert(length(ref p) == 5.0)
    assert(p == Point { x: 3, y: 4 })
}
```

`impl Equal for Point from fields` asks the compiler to write the comparison.

## 4. Enums and `match`

An enum value is one of several variants, and a variant can carry fields. A `match` must
name every variant, or end with `_`.

```crk test
enum Shape {
    Circle { radius: i32 },
    Box { width: i32, height: i32 },
    Empty
}

fn across(shape: Shape) -> i32 {
    match shape {
        Shape.Circle { radius } { return 2 * radius }
        Shape.Box { width, height: _ } { return width }
        Shape.Empty { return 0 }
    }
}

test "enums" {
    assert_equal(across(Shape.Circle { radius: 4 }), 8)
    assert_equal(across(Shape.Box { width: 3, height: 9 }), 3)
    assert_equal(across(Shape.Empty), 0)
}
```

`match` also takes numbers and strings. A `str` or a `[]u8` needs `_` at the end.

```crk test
fn size(name: str) -> i32 {
    match name {
        "s", "small" { return 1 }
        "l", "large" { return 3 }
        _ { return 2 }
    }
}

test "text" { assert_equal(size("large"), 3) }
```

## 5. Errors

An error is a value of an `error` enum. A function that returns `E!T` gives a `T` or an
`E`. `fail` leaves the function with an error, `try` passes one on, and `catch` handles it.
The compiler refuses a call whose error is ignored. A variant can carry up to 8 bytes.

```crk test
error ParseError {
    Empty = "empty input",
    Digit { at: u32 } = "not a digit"
}

fn parse(bytes: []u8) -> ParseError!u32 {
    if bytes.len == 0 { fail ParseError.Empty }
    mut total: u32 = 0
    for i in 0..bytes.len {
        let byte = bytes[i]
        if byte < '0' or byte > '9' { fail ParseError.Digit { at: i as u32 } }
        total = total * 10 + (byte - '0') as u32
    }
    return total
}

test "errors" {
    assert_equal(try parse("42"), 42)
    assert_equal(parse("") catch 7, 7)
    let value = parse("4x") catch |why| {
        match why {
            ParseError.Digit { at } { assert_equal(at, 1) }
            ParseError.Empty { assert(false) }
        }
        return
    }
    assert_equal(value, 0)
}
```

## 6. Buffers and memory

No storage is hidden. A function that allocates takes an allocator, and running out of
memory is an error like any other. A `Buffer` owns its storage and frees it after its
last use.

```crk test
import "base:mem"

fn squares(heap: mut Allocator, n: u32) -> mem.Error!Buffer(u32) {
    mut out = try buffer.reserve(u32, mut heap, n as usize)
    for i in 0..n { try buffer.push(mut out, i * i) }
    return move out
}

test "buffers" {
    mut heap = system_allocator()
    let values = try squares(mut heap, 4)
    assert_equal(values.len, 4)
    assert_equal(values[3], 9)
}
```

## 7. Ownership and borrowing

A value that owns storage has one owner. `move` gives it away; the old name cannot be
used after that. A slice such as `[]u32` borrows storage, and the owner cannot change
while the slice is in use. The compiler checks both, at no cost when the program runs.

```crk test
import "base:mem"

fn largest(items: []u32) -> u32 {
    mut best: u32 = 0
    for item in items { if item > best { best = item } }
    return best
}

fn finish(items: Buffer(u32)) -> usize { return items.len }

test "ownership" {
    mut heap = system_allocator()
    mut items = try buffer.reserve(u32, mut heap, 2)
    try buffer.push(mut items, 5)
    try buffer.push(mut items, 9)

    assert_equal(largest(items), 9)
    let tail = view(items)[1..2]
    assert_equal(tail[0], 9)

    try buffer.push(mut items, 1)
    assert_equal(finish(move items), 3)
}
```

`defer f(x)` runs a call at the end of the block, also when an error leaves it.

## 8. Text and modules

Text is bytes in UTF-8. A literal such as `"a,b"` can be used wherever a function reads
`[]u8`. `import "core:bytes"` brings in a module of the library, and its functions are
called through its name. A file of your own project is a module too:
`import shapes.{Point, length}` takes two `pub` names from `shapes.crk`.

```crk test
import "core:bytes"
import "core:text"

fn count(line: []u8, separator: u8) -> i32 {
    mut parts = 0
    let split = bytes.split(line, separator)
    for _ in split { parts += 1 }
    return parts
}

test "text" {
    assert_equal(count("a,b,c", ','), 3)
    assert(bytes.starts_with("tour.crk", "tour"))

    mut heap = system_allocator()
    let name = try text.from_slice(mut heap, "Zoë")
    assert_equal(text.len(ref name), 4)
}
```

`text.Text` owns bytes that were checked to be UTF-8; its length counts bytes.

`base:` modules need no operating system. `core:` modules are the standard library.

## 9. Permissions

A program can touch the outside world only through the `Host` that `main` receives. A
function that has no `Host`, or part of one, cannot open a file or read the clock.

```crk test
import "core:host"
import "core:io"

fn greet(out: ref host.Stream) -> io.Error!void {
    try io.write_stream(out, "hello\n")
}

fn main(system: host.Host) -> io.Error!void {
    try greet(ref system.stdout)
}
```

```text
hello
```

A `[permissions]` table in `crank.toml` limits what each library of a project may use,
for example `codec = []` for a library that needs nothing (SPEC.md, "Permissions per
library").

## 10. Tasks

A scope starts tasks and waits for all of them at its closing brace, so no task outlives
the data it borrows. `task.sequential()` runs them in order. `task.parallel(host)` uses
threads in a native build with `--threads N`, and gives the same result.

```crk test
fn sum(items: []i32) -> i32 {
    mut total = 0
    for item in items { total += item }
    return total
}

fn both(left: []i32, right: []i32) -> task.Error!i32 {
    mut total = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let a = try spawn tasks, sum(left)
        let b = try spawn tasks, sum(right)
        total = try task.join(move a) + try task.join(move b)
    }
    return total
}

test "tasks" {
    let items = [4]i32 { 1, 2, 3, 4 }
    assert_equal(try both(view(items)[0..2], view(items)[2..4]), 10)
}
```

## Where to go next

- `crank new hello` makes a project; see [start a project](../reference/project-creation.md).
- [All documents](../README.md), with the library by topic.
- [Programs written in Crank](../../applications/) and the [examples](../../examples/).
- `./crank --explain E172` explains a code that the compiler reports.
