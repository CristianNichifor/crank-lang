# Quick reference for coding agents

A short, tested sheet of current Crank syntax for coding agents and outside
tools. [SPEC.md](../../SPEC.md) is the authority; this page only collects the
forms that are most often guessed wrong. Every `crk test` block below runs
in CI through `./crank test docs --docs`.

## Check after each edit

`./crank check FILE --json --watch` stays and prints one JSON object per line:
one at the start and one after each change to a file of the program. `ok`,
`diagnostics` and `issues` are those of `crank check --json`; `round` and
`changed` say which edit was answered. See
[check on every save](../guides/compiler-guide.md#check-on-every-save).

## Files, modules and calls

- Source files end in `.crk`. Comments are `//`; `///` comments are docs.
- A bundled module is imported whole and used through its namespace:
  `import "core:text"` then `text.from_bytes(b)` and the type `text.Text`.
  `import "base:mem"` gives `mem.Error`. Selecting from a bundled module is E203.
- A project file is imported by selection: `import shapes.{area, Point}`.
- `pub` makes a declaration importable; `export` is for functions (entry points,
  C exports) and allocator descriptors.
- Every call is a plain or qualified function call, `f(x)` or `module.f(x)`.
  There are no methods: `x.f(y)` is E295 and a trait method is called as
  `Trait.method(x, y)` (E228).
- Records are `type Name { field: T }`, values `Name { field: value }`; a
  record field that owns storage is moved in with `field: move value`.
- Assignment is a statement. `let` binds an immutable value, `mut` a mutable one.
  `if` and `match` are statements, never values.
- `match` takes enum variants, numbers and ranges, or strings: `match word { "-n", "--name" { ... } _ { ... } }`
  for a `str` or a `[]u8`. It needs `_` (E702). Write `match view(b)` for a `Buffer(u8)` and
  `match text.as_bytes(t)` for a `text.Text` (E704).

## Functions, errors, `fail`, `try` and `catch`

An error type is always a declared `error` enum: `E!T` is a `T` or an `E`.
A bare `!T` and `fail "text"` are E316.

```crk test
error ParseError { Empty = "empty input", Digit = "not a digit" }

fn digit(byte: u8) -> ParseError!u32 {
    if byte < '0' or byte > '9' { fail ParseError.Digit }
    return (byte - '0') as u32
}

fn parse(bytes: []u8) -> ParseError!u32 {
    if bytes.len == 0 { fail ParseError.Empty }
    mut total: u32 = 0
    for byte in bytes { total = total * 10 + try digit(byte) }
    return total
}

fn checked(bytes: []u8) -> ParseError!u32 {
    let value = parse(bytes) catch |why| {
        print("failed:", error_name(why))
        fail why
    }
    return value
}

test "typed errors" {
    assert_equal(try parse(view("42")), 42)
    assert_equal(parse(view("4x")) catch 0, 0)
    assert_equal(checked(view("")) catch 7, 7)
}
```

- `fail E.Variant` leaves the function with that error after the same cleanup
  as `return`. `try` propagates; `expr catch fallback` and
  `expr catch |e| { ... }` handle. An ignored error value is rejected.
- A function returning `E!void` succeeds at its closing brace.
- `error Load { include mem.Error, include fs.Error, BadHeader = "bad header" }`
  combines enums, so `try` of either kind is accepted in a `Load!T` function.
- A variant may carry named fields of plain data, at most 8 bytes together:
  `error Bad { At { line: u32 } = "bad line", Empty }`, `fail Bad.At { line: n }`,
  and in `match why { Bad.At { line } { ... } Bad.Empty { ... } }`. The message stays static.
- One arm may name several variants when their patterns bind the same names with the
  same types: `E.A { at, size: _ }, E.B { at } { ... }`.
- Running out of memory is `mem.Error.OutOfMemory` of `base:mem`; every
  allocating call is fallible and needs `try`.

### A handler with one exit

Use `catch fail` to translate an error and `catch return` to choose an
exit status when the cause is unused. Keep `catch |why| { ... }` when
the diagnostic needs the cause, as in `checked` above. Keep cleanup and
other work in the block. The editor offers **Simplify unused catch
binding** for a single exit with an unused name and no comments.

```crk test
import "core:parse"

error Input { Invalid = "invalid quantity" }

fn quantity(text: []u8) -> Input!u8 {
    let count = parse.value(u8, text) catch fail Input.Invalid
    return count
}

fn status(text: []u8) -> i32 {
    let count = quantity(text) catch return 2
    if count == 0 { return 1 }
    return 0
}

test "translate a parse failure and choose a status" {
    assert_equal(status("7"), 0)
    assert_equal(status("0"), 1)
    assert_equal(status("256"), 2)
}
```

## Generics and `comptime`

Generic data takes `comptime` type parameters in parentheses, and is applied
the same way: `Pool(T)`, `Buffer(u8)`, `Pair(i32)`. A call passes every
`comptime` argument or none. With none, argument types, a known result type
and typed returns of closures with known inputs can supply them.
For example, `mut bytes: Buffer(u8) = try buffer.reserve(mut heap, 16)`
gets the element type from the binding. Without a known result type,
write `buffer.reserve(u8, mut heap, 16)`.

```crk test
type Pair(comptime T: Type) { left: T, right: T }

fn swapped(comptime T: Type, pair: Pair(T)) -> Pair(T) {
    return Pair(T) { left: pair.right, right: pair.left }
}

test "comptime arguments" {
    let pair = Pair(i32) { left: 1, right: 2 }
    assert_equal(swapped(i32, pair).left, 2)
    assert_equal(swapped(pair).right, 1)
}
```

Bounds use `where`: `fn f(comptime T: Type, x: T) where T: Equal`. Traits are
`trait Name { fn m(self: ref Self) -> R }` and `impl Name for Type { ... }`;
dispatch is static. `a == b` on a record or enum means `Equal.equal(a, b)` (E223 without an impl).
`Equal` needs no import. `impl Equal for Point from fields` writes `equal()` for you:
every field of a record, or the variant then its payload of an enum (E237 names
a field whose type has no `Equal`).

With `import "core:sort"`, use `impl sort.Ordered for Point from fields`
for lexicographic order on a concrete type that also implements `Equal`.
Each field needs an ordering. Enums compare
variants in declaration order, then the active payload. See the
[sorting example](../../tests/pass/traits-derived-order.crk).

## Parameters: `ref`, `mut`, `move`

The mode is written on the parameter and again at the call site.

```crk test
type Counter { hits: i32 }

fn bump(counter: mut Counter, by: i32) { counter.hits += by }
fn hits(counter: ref Counter) -> i32 { return counter.hits }

test "modes at the call site" {
    mut counter = Counter { hits: 0 }
    bump(mut counter, 2)
    assert_equal(hits(ref counter), 2)
}
```

An owner (a `Buffer`, a record that holds one, a token) is moved with
`move value`; a second use after a move is E160. After
`if done { return move value }` the value is still usable. In a loop, leave it
(`return`, `break`) after moving an owner from outside. A `mut` owner may get
another value, also after a move: `name = try clone(mut heap, other)`. One field
leaves a record that ends there with `return move p.items` or
`let items = move p.items`. A function may return a
borrow of a `ref` parameter, such as `fn payload(e: ref Entry) -> []u8`.

### Borrowing through a generic record

Declare the field as `ref T` and initialize it with `ref place`. The type
argument names the value type. For example, `Pick(i32)` borrows an `i32`.
Keep the owner unchanged until the [last use of the borrow](stored-views.md#reference-fields).

```crk test
type Pick(comptime T: Type) { item: ref T }

fn pick(comptime T: Type, item: ref T) -> Pick(T) {
    return Pick(T) { item: ref item }
}

test "borrow an element through a generic record" {
    mut values = [2]i32 { 3, 5 }
    let chosen = pick(i32, ref values[1])
    assert_equal(chosen.item, 5)
    values[1] = 8
    assert_equal(values[1], 8)
}
```

### Slice parameters borrow the argument

A read-only `[]T` parameter already borrows an array, a `Buffer(T)` or another
slice for the call, so pass the storage itself. `view(x)` there is the same
borrow written twice: nothing is copied either way and the loan ends with the
call. A `mut []T` parameter takes `mut x`, never `mut view(x)` (E110).

```crk test
import "base:mem"

fn total(items: []i32) -> i32 {
    mut sum = 0
    for x in items { sum += x }
    return sum
}

fn first(comptime T: Type, items: []T) -> T { return items[0] }

fn raise(items: mut []i32) { items[0] += 1 }

test "pass the storage, not a view of it" {
    mut table = [4]i32 { 1, 5, 2, 8 }
    mut heap = system_allocator()
    mut grown = try buffer.reserve(i32, mut heap, 2)
    try buffer.push(mut grown, 3)
    let tail: []i32 = table[2..4]
    let whole: []i32 = table
    let snapshot = table
    assert_equal(total(table), 16)
    assert_equal(total(grown), 3)
    assert_equal(total(tail), 10)
    assert_equal(total(whole), 16)
    assert_equal(total(view(table)), 16)
    raise(mut table)
    assert_equal(first(view(table)), 2)
    assert_equal(first(i32, table), 2)
    assert_equal(snapshot[0], 1)
}
```

Keep `view` where it does work the parameter cannot do:

- A generic `[]T` parameter infers `T` only from a slice: `first(table)` is
  E360, so write `first(view(table))` or `first(i32, table)`.
- A `str` variable is not a slice: `bytes.starts_with(view(word), "a")`.
  Only a string literal converts by itself (E103 otherwise).
- A local needs a slice type to borrow: `let whole: []i32 = table` and
  `let part = table[1..3]` are slices, as is `let whole = view(table)`.
  A bare `let snapshot = table` copies the array.
- A callee that returns a slice of its parameter borrows the same storage with
  either spelling: changing `table` while the result is live is E172.

`./crank fix view-arguments FILE --diff` shows the views it can prove
redundant, and without `--diff` removes them. It is not part of
`crank fix syntax`. It only touches `f(view(place))` where `f` is a declared
function without `comptime` parameters, the parameter is a read-only `[]T`,
`place` is a name or field path of exactly that element type and the result is
void or a plain value. The rewritten file must emit the same C and Direct Wasm,
or the place stays as it was.

One call or record can borrow disjoint slices of a named base. The checker
can prove boundaries such as `2 * n` and `n + n` equal for an immutable
integer `n`. Arithmetic and bounds checks still run in source order.
See [stored views](stored-views.md).

One call can also borrow different fields of one record, as in
`scan(mut p.tokens, p.text[p.at..], mut p.count)`, also when the record holds
views or a `mut []T` field: `put(mut w.out, mut w.at)`.
An inner call may change the record first, as in `push(mut p.out, try next(mut p))`,
when it returns plain data and the outer argument has no index.

## Closures and `ref fn`

A closure literal is `fn [captures](params) -> R { body }`, captures being
`copy x`, `ref x` or `mut x`. It is only an argument to a `ref fn` parameter,
which borrows the callable for the call; types it leaves out come from that
parameter. `own fn` values escape and are made with `try closure_in(mut arena, literal)`.

```crk test
fn count_if(items: []i32, keep: ref fn(i32) -> bool) -> i32 {
    mut count = 0
    for x in items {
        if keep(x) { count += 1 }
    }
    return count
}

test "ref fn" {
    let values = [4]i32 { 1, 5, 2, 8 }
    let limit = 3
    assert_equal(count_if(view(values), fn [copy limit](x) { return x > limit }), 2)
}
```

## Buffers, arenas and explicit allocators

There is no implicit allocator. Allocating calls take one as `mut`:
`system_allocator()`, an `Arena` or a forwarded `Allocator`.

```crk test
import "base:mem"

error Error { include mem.ArenaError, include mem.Error }

fn squares(space: mut Arena, n: u32) -> Error!Buffer(u32) {
    mut out = try buffer.reserve(u32, mut space, n as usize)
    for i in 0..n { try buffer.push(mut out, i * i) }
    return move out
}

test "arena buffer" {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let values = try squares(mut space, 4)
    assert_equal(values[3], 9)
    let part: []u32 = view(values)[1..3]
    assert_equal(part.len, 2)
}
```

A test fails when it ends with more live allocations than it began with.

## Split bytes and update a map entry

`bytes.split_once` returns `Some(SplitPair)` at the first separator. Both
`left` and `right` borrow the input. A trailing separator gives an empty
`right`. Only a missing separator gives `None`.

For a [map](map.md) of `u32`, `get_or_add` lends one mutable `u32`.
Bind it with `let ... = mut try` and write through the name directly.
Insertion can allocate. Finish using the entry before accessing the map again.

```crk test
import "core:bytes"
import "core:map"
import "core:option"

test "count bytes by label" {
    mut heap = system_allocator()
    mut sizes = try map.new(u32, mut heap, 1)
    match bytes.split_once("note:a:b", ':') {
        option.Option.Some(parts) {
            let size = mut try map.get_or_add(mut sizes, parts.left, 0)
            size += parts.right.len as u32
        }
        option.Option.None { assert(false) }
    }
    assert_equal(try map.get(sizes, "note"), 3)
}
```

## Cleanup: `defer`, `Cleanup`, `MustConsume`

- `defer call(...)` runs at block exit, error exits included. `defer end(move x)`
  hands `x` over there; until then `x` can be used, but not moved.
- `impl cleanup.Cleanup for T { fn cleanup(self: mut Self) { ... } }` (after
  `import "base:cleanup"`) runs once when the value is destroyed; it cannot fail.
- `impl cleanup.MustConsume for T {}` makes leaving a value unconsumed E331. It
  is ended by a consuming function: `try close(move f)`.

## Capabilities and `main`

`main` takes `()` or `(host: Host)`. The `Host` is the only authority to the
OS: `with IO = stdio(host) { ... }` binds the standard streams for functions
declared `using IO`. `host.files` is a `DirectoryAccess` for the working directory;
files opened through `core:dir` are `FileAccess`s, which are `MustConsume`
(`defer fs.discard(move file)` right after opening, or `try fs.close(move file)`).

Use `try fs.read(mut file, mut data)` to advance the cursor or
`try fs.read_at(mut file, mut data, offset)` to leave it in place.
Both return a byte count and require exclusive access to the file and
destination. The byte offset is a `u64`. To require a full buffer, use
`fs.read_exact` or `fs.read_exact_at` with the same argument order.

```crk test
import "core:io"

fn main(host: Host) -> io.Error!void {
    with IO = stdio(host) {
        try io.write_all(view("hello\n"))
    }
}
```

```text
hello
```

## Tasks

```crk test
fn double(n: i32) -> i32 { return 2 * n }

fn total() -> task.Error!i32 {
    mut sum = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let a = try spawn tasks, double(2)
        let b = try spawn tasks, double(3)
        sum = try task.join(move a) + try task.join(move b)
    }
    return sum
}

test "structured tasks" { assert_equal(try total(), 10) }
```

`task.parallel(host)` borrows the `Host` and runs tasks on threads in a native
build with `--threads N`. What a spawn passes must be `task.Givable` (no C pointer
or `CFn` in any field, E304); what two tasks hold by `ref` at once must be
`task.Shareable` (no host token with a position, E172). The compiler derives both
from the fields; you never write `impl` for them (E238). After
`import "base:task"` they are bounds: `where T: task.Givable`.

## Borrowed trait views

Both shared and exclusive trait views can live in explicitly typed locals
through their last use. Only the exclusive view can access its receiver
during the loan. Use qualified
method calls and pass a named record or a plain field. A shared
result can retain multiple candidate lenders. An exclusive result borrows
one mutable parameter. Bind either result with an explicit type and finish
using it before touching the backing storage. See [borrowed dispatch](borrowed-dispatch.md).

```crk test
trait Value { fn get(self: ref Self) -> i32 }
type Meter { reading: i32 }
impl Value for Meter { fn get(self: ref Self) -> i32 { return self.reading } }

test "finish the shared loan before writing" {
    mut meter = Meter { reading: 4 }
    let item: ref dyn Value = dyn(Value, ref meter)
    assert_equal(Value.get(item), 4)
    meter.reading += 1
    assert_equal(meter.reading, 5)
}
```

## Communication and I/O

For a generic byte reader, use [`core:io_source`](io-source.md) with
`where S: io_source.Source`. Call `try io_source.read_once(mut source, mut chunk)`
with nonempty storage. It rejects counts larger than the destination with
`io_source.Error.InvalidReadCount`. Process the returned prefix before
reusing the buffer. A short read can precede more data. Zero means EOF.
[`core:io_sink`](io-sink.md) supplies the corresponding `write_all`.

For messages, [`sync.channel_of`](sync.md) accepts integers and booleans.
Use [`sync.record_channel`](sync.md#four-field-records) for a `sync.Record`
with four independently chosen integer or boolean fields.
A full send or empty receive fails immediately. Either task may run first.
Use [`base:atomic` with Wasm workers](wasm-workers.md#shared-counters-and-claims)
for a fixed shared counter in the worker runner.

[Clang Wasm on Node](wasm-workers.md#independent-file-reads-on-node) can run
independent file reads with explicit `--read-file` grants.
For native file I/O, `--threads` alone keeps calls on the caller. Hosted Linux, macOS and Windows builds can use [`--target native --threads 2 --parallel-io`](../design/threads-and-task-io.md#parallel-file-io)
for 2 to 32 direct `fs.read`, `fs.read_at`, `fs.write` or `fs.sync` spawns
in one parallel `join_all` scope. Leave joins implicit. Use stable inputs,
exclusive outputs and independent storage budgets.
On [Windows](../design/threads-and-task-io.md#windows-file-reads), use
exclusively held stable synchronous local disk files in binary mode. Check
`tasks[].io_candidate` in `crank effects FILE` before building.
Separate options cover [read groups](../design/threads-and-task-io.md#t3a-guarded-read-pairs),
[literal writes](../design/threads-and-task-io.md#guarded-writes) and
[read deadlines](../design/threads-and-task-io.md#file-read-deadlines).

For TCP, [the launcher](../../tools/connected_stream/README.md)
must grant a connection. The `network` permission by itself cannot supply one.
Use `--network` on POSIX or Windows with any of the four backends.
[`net.take`](net.md) claims a preconnected stream. `net.dial` and
`net.accept_once` require exact endpoint grants. All three consume the
host. Use `net.batch` and `--also-peer` for two to eight successive
connections in one guest. Both Wasm backends use hosted `env` imports.
WASI Preview 1 supports one [preconnected stream](../../HOST-ABI.md#wasi-socket) with `--wasi-socket` or one guest dial or accept with `--wasi-requests`.

[`process.run_timeout`](process.md) bounds retained bytes per stream and
the wait for a direct child. Setup and cleanup can exceed the wait budget.
For chunked input, [`core:json_lines`](json-children.md#reading-json-lines-in-bounded-space)
borrows caller storage for one line. [`parse.unsigned_decimal`](error-context.md)
reports a byte offset through a mutable detail record on failure.

## Tests and traps

```crk test
fn at(values: []i32, index: usize) -> i32 { return values[index] }

test "plain test" { assert(1 + 1 == 2) }

test "out of bounds traps" traps index_out_of_bounds {
    let values = [2]i32 { 1, 2 }
    print(at(view(values), 5))
}
```

`crank test FILE` runs the `test` blocks; `--backend all` runs the
interpreter, native C, Clang Wasm and Direct Wasm. In a test, use `assert`,
not `fail`.

## `unsafe` and C

Raw pointers (`base:ptr`) and calls to `extern "C" fn` declarations need a
lexical `unsafe { ... }` block. Where `crank.toml` has a `[permissions]` table,
the library needs `unsafe` and `extern` there. See [c-interop.md](c-interop.md).

## Not Crank

| Wrong guess | Crank |
| --- | --- |
| `Vec<T>`, `Name[T]`, `Name<T>` | `Buffer(T)`, `Pool(T)`, `Name(T)` |
| `Result<T, E>`, `!T`, `anyerror!T` | `E!T` with a declared `error E { ... }` |
| `return Err(x)`, `throw`, `fail "text"` | `fail E.Variant` |
| `x?`, `try!(x)` | `try x` |
| `x.method(y)`, `impl T { fn m(&self) }` | `module.f(x, y)`, `Trait.m(x, y)` |
| `&x`, `&mut x` | `ref x`, `mut x` at both ends |
| `let mut x`, `var x` | `mut x = ...` |
| `@attribute`, `#[derive]`, `@import` | none; `import "core:text"` |
| `use std::...`, `import { a } from` | `import "core:name"`, `import file.{a}` |
| `\|x\| x + 1` closures | `fn [copy y](x) { return x + y }` to a `ref fn` |
| `String`, `&str` for bytes | `[]u8`, `text.Text`, `Buffer(u8)` |
| global allocator, `new`, `Box::new` | an explicit `mut` allocator argument |
| `async`/`await`, `go f()` | `try task_scope`, `spawn`, `task.join` |
| `let y = if c { a } else { b }` | assign in each branch |
| `panic!`, `unreachable!` | `assert(...)`, a trap |
| "Crank uses LLVM" | Crank emits C (built by Clang), Clang Wasm and Direct Wasm, plus an interpreter |
