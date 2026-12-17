# Final syntax: one readable form for Crank 1.0 (proposal)

Status: proposal for the owner, 2026-12-17; the compiler is unchanged. Examples are
in the proposed form; *(not built)* marks a feature missing even today. Inputs:
[SPEC.md](../../SPEC.md), the [agent quick reference](../reference/agent-quick-reference.md),
[syntax ergonomics](syntax-ergonomics.md) (approved 2026-12-12), the core depth
design on branch `docs/phases-a-f`, a naming audit of `base/` and `core/`, and
a read test in which fresh haiku and sonnet readers explained unseen snippets.

## 1. Principles

1. Reading a line aloud says what it does; words over sigils and abbreviations.
2. One obvious form for each thing; the old form is deleted, not deprecated (before 1.0).
3. Calls are plain or qualified: `f(x)`, `module.f(x)`, `Trait.method(x)`; no `x.f()`.
4. Nothing hidden: allocators, capability tokens and `ref`/`mut`/`move` are written at the call.
5. `if` and `match` are statements; no attributes, no macros.
6. Libraries are layered `base:` (language), `core:` (portable library), `vendor:` (outside code).

## 2. Tour

### Modules and imports

```crk
import "core:text"              // a bundled module, used as text.f(...)
import "core:file"              // today core:fs
import shapes.{area, Point}     // a project file, by selection
```

### Constants and variables

```crk
public const PAGE_SIZE: usize = 4096

let limit = 10          // immutable
mut total: u32 = 0      // mutable
```

### Functions and parameters

```crk
type Counter { hits: i32 }

fn bump(counter: mut Counter, by: i32) { counter.hits += by }
fn hits(counter: ref Counter) -> i32 { return counter.hits }
fn keep(items: mut Buffer(Counter), counter: Counter) fails memory.Error {
    try buffer.push(mut items, move counter)
}
```

The mode is written on the parameter and again at the call: `bump(mut c, 2)`.

### Records

```crk
public type User { name: Buffer(u8), private id: u64, age: u16 }

let user = User { name: move name, id, age: 30 }   // field shorthand: id
```

### Enums with fields

```crk
enum Shape { Empty, Circle(f64), Rect { width: f64, height: f64 } }

fn area(shape: Shape) -> f64 {
    match shape {
        Shape.Empty { return 0.0 }
        Shape.Circle(radius) { return 3.14159 * radius * radius }
        Shape.Rect { width, height } { return width * height }
    }
}
```

### Distinct types

```crk
public distinct type UserId = u64 { wrap, unwrap }
let id = UserId.wrap(42)
```

### Generics and compile-time arguments

```crk
type Pair(comptime T: Type) { left: T, right: T }

fn larger(comptime T: Type, pair: Pair(T)) -> T where T: Ordered {
    if Ordered.less(pair.left, pair.right) { return pair.right }
    return pair.left
}
```

### Traits and implementations

```crk
trait Shape { fn area(self: ref Self) -> f64 }
type Square { side: f64 }

implement Shape for Square {
    fn area(self: ref Self) -> f64 { return self.side * self.side }
}

type Point { x: i32, y: i32 }
implement Equal for Point from fields          // (not built) field by field
implement Hashable for Point from fields       // (not built)

fn log_line(out: ref dynamic Writer, line: []u8) fails io.Error {   // (not built)
    try Writer.write(out, line)
}
```

`a == b` means `Equal.equal(a, b)`; `dynamic Writer` is a runtime view.

### Errors

```crk
error ParseError { Empty = "empty input", Digit = "not a digit" }

fn digit(byte: u8) -> u32 fails ParseError {
    if byte < '0' or byte > '9' { fail ParseError.Digit }
    return (byte - '0') as u32
}

fn parse(bytes: []u8) -> u32 fails ParseError {
    if bytes.len == 0 { fail ParseError.Empty }
    mut total: u32 = 0
    for byte in bytes { total = total * 10 + try digit(byte) }
    return total
}

fn parse_or_report(bytes: []u8) -> u32 fails ParseError {
    let value = parse(bytes) catch error why {
        print("failed:", error_name(why))
        fail why
    }
    return value
}
```

`try` passes the error up, `x catch fallback` replaces it, `catch error why { }`
handles it. A function that `fails E` and returns nothing succeeds at its end.

### Control flow

```crk
fn classify(byte: u8) -> u8 {
    match byte {
        '0' through '9' { return 1 }
        'a' through 'z', 'A' through 'Z' { return 2 }
        _ { return 0 }
    }
}

fn scan(rows: [][]i32) -> bool {
    outer: for row in rows {
        for i in 0..row.len {
            if row[i] == 0 { break outer }
            if row[i] < 0 { continue outer }
        }
    }
    mut left = 3
    while left > 0 { left -= 1 }
    return false
}
```

### Closures

```crk
fn count_if(items: []i32, keep: ref fn(i32) -> bool) -> i32 {
    mut count = 0
    for x in items { if keep(x) { count += 1 } }
    return count
}

let limit = 3
let big = count_if(view(values), fn [copy limit](x) { return x > limit })
```

### Buffers, slices, arenas and allocators

```crk
import "base:memory"

error Error { include memory.ArenaError, include memory.Error }

fn squares(space: mut Arena, n: u32) -> Buffer(u32) fails Error {
    mut out = try buffer.reserve(u32, mut space, n as usize)
    for i in 0..n { try buffer.push(mut out, i * i) }
    return move out
}

test "arena buffer" {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let values = try squares(mut space, 4)
    let part: []u32 = view(values)[1..3]
    assert_equal(part.len, 2)
}
```

### Cleanup: defer, Cleanup, MustConsume

```crk
import "base:cleanup"

type Lock { id: u32 }

implement cleanup.Cleanup for Lock {
    fn cleanup(self: mut Self) { release(self.id) }
}

fn save(folder: ref DirectoryCapability, name: ref path.Path, data: []u8) fails file.Error {
    mut output = try directory.create(ref folder, ref name)
    defer file.discard(move output)          // FileCapability is MustConsume
    try file.write(mut output, data)
}
```

### Capabilities

```crk
import "core:io"

fn greet() using IO fails io.Error { try io.write_all("hello\n") }

fn main(host: Host) fails io.Error {
    with IO = standard_io(host) { try greet() }
}
```

`Host` is the only authority; `host.files` is a `DirectoryCapability`.

### Tasks

```crk
fn double(n: i32) -> i32 { return 2 * n }

fn total() -> i32 fails task.Error {
    mut sum = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let a = try spawn double(2) in tasks
        let b = try spawn double(3) in tasks
        sum = try task.join(move a) + try task.join(move b)
    }
    return sum
}
```

### Unsafe and C

```crk
import "base:pointer"

extern "C" fn strlen(text: Pointer(c.Char)) -> usize;
extern "C" fn set_callback(callback: CFunction(i32) -> void) -> void keeps callback;  // keeps: (not built)

export extern "C" fn checksum(data: []u8) -> u32 {
    mut sum: u32 = 0
    for byte in data { sum = int.wrapping_add(sum, byte as u32) }
    return sum
}
fn length_of(text: Pointer(c.Char)) -> usize { unsafe { return strlen(text) } }
```

### Tests, traps and doc comments

```crk
/// Returns the element at index; traps when it is out of bounds.
fn at(values: []i32, index: usize) -> i32 { return values[index] }

test "plain test" { assert_equal(1 + 1, 2) }

test "out of bounds traps" traps index_out_of_bounds {   // (not built) today R004
    let values = [2]i32 { 1, 2 }
    print(at(view(values), 5))
}
```

## 3. Changes from today

"Read aloud" is how a newcomer would say the line. Each change is one mechanical
rewrite with no transition period.

| Today | Proposed | Why (read aloud) | Breaking? |
| --- | --- | --- | --- |
| `-> E!T`, `-> E!void` | `-> T fails E`, `fails E` | "returns T, fails with ParseError" instead of "E bang T"; pairs with `fail` | yes, every fallible signature |
| `catch \|why\| { }` | `catch error why { }` | pipes are a sigil; "catch the error, call it why" | yes |
| `'0'..='9'` (match arms) | `'0' through '9'` | `..=` is unreadable; "zero through nine" is inclusive in English | yes, match arms only |
| `0..n`, `s[1..3]` | keep | approved 2026-12-12; half-open is the only range form | no |
| `spawn tasks, f(x)` | `spawn f(x) in tasks` | "spawn f in tasks"; the comma says nothing | yes |
| `impl X for T` | `implement X for T` | `impl` is Rust-only shorthand; `fn` stays, as it is universal | yes, 278 lines |
| `pub` | `public` | pairs with the existing `private` field word | yes, 59 lines |
| `ref any Writer` / `dyn` (design) | `ref dynamic Writer`, `dynamic(Writer, ref f)` | read test: `any` 0/2, `dyn` 2/2; the whole word keeps that meaning | not built |
| `Eq` (`eq`) | `Equal` (`equal`) | read test 2/2 for both; "Eq" was the owner's own example of confusion | yes, tests and SPEC |
| `Ord` | `Ordered` (method `less`) | abbreviation; "Score is ordered" | yes, 76 lines |
| `Hash` | `Hashable` (method `hash`) | a trait names what a type can do | yes, 32 lines |
| `Iter`, `IterMut` | `Iterable`, `MutableIterable` | "Iter" reads as a verb | yes, 78 lines |
| `drop.Drop` / `drop` | `cleanup.Cleanup` / `cleanup` | "Drop" is Rust jargon; matches the cleanup design's words | yes, 91 lines |
| `MustConsume` | keep | already words | no |
| `DirCap`, `FileCap`, `AnywhereCap` | `DirectoryCapability`, `FileCapability`, `AnywhereCapability` | "Cap" also means capacity | yes, 168 lines |
| `attenuate` | `restrict` | plain verb, same meaning | yes |
| `ByteBuf`, `core:bytebuf`, `bytebuf_*` | `ByteBuilder`, `core:byte_builder` | matches `TextBuilder`; "buf" is an abbreviation | yes |
| `core:fs`, `core:dir` | `core:file`, `core:directory` | "fs" and "dir" are abbreviations | yes, ~500 lines |
| `base:mem`, `base:ptr`, `Ptr` | `base:memory`, `base:pointer`, `Pointer` | spelled out; churn is one rename | yes, ~1700 lines |
| `CFn` | `CFunction` | abbreviation | yes |
| `assert_eq` | `assert_equal` | "assert equal"; 2033 lines, one rewrite | yes |
| `stdio(host)` | `standard_io(host)` | the function is not an OS name; `stdin`/`stdout`/`stderr` stay | yes |
| `buffer_push(...)`, `buffer_reserve(...)` | `buffer.push(...)`, `buffer.reserve(...)` | builtins follow the `module.f` rule like core does | yes (see question 6) |
| `traps R004` | `traps index_out_of_bounds` | a code says nothing to a reader | yes, tests only |
| `Cell`, `Order` (atomics) | `AtomicCell`, `MemoryOrder` | clash with sharing `Cell` and with `Ordered` | yes |
| `seq_cst`, `acq_rel` | `sequentially_consistent`, `acquire_release` | abbreviations | yes |
| `load_le`, `store_le` | `load_little_endian`, `store_little_endian` | "le" is cryptic | yes |
| `int.mul_wide`, `int.add_carry` | `int.multiply_wide`, `int.add_with_carry` | spelled out | yes |
| `os.args`, `os.env` | `os.arguments`, `os.environment` | spelled out | yes |
| `Span` (three copies), `Part` | one `ByteRange` | "Span" is jargon; one shared type | yes |
| `fn`, `let`, `mut`, `ref`, `move`, `own` | keep | universal, or already words | no |
| `comptime` | keep | one concept word, well known from Zig; see question 3 | no |
| `->` | keep | universal; `returns` would add a word to every signature | no |
| `fn [copy x](y)` captures | keep | approved 2026-12-12 | no |
| `'0'` byte literals, `"..."` as `[]u8` | keep | approved 2026-12-12 | no |
| `=>`, `::`, `@`, `#[...]` | none (none today) | match arms are blocks; paths use `.` | no |
| `u8`..`u64`, `i8`..`i64`, `usize`, `f64`, `//`, `///` | keep | universal; width is the point | no |
| `len` | keep | universal; see question 4 | no |
| `keeps cb` (design) | keep | read test 2/2 | not built |
| `impl X for T from fields` (design) | `implement X for T from fields` | read test 4/4 | not built |

## 4. Questions for the owner

1. **Error result spelling.** `-> u32 fails ParseError` or keep `-> ParseError!u32`?
   *Recommended: `fails`.* It is the largest rewrite (every fallible signature),
   but the bang is the last sigil a reader must be taught, and `fail`/`fails`
   tell one story. A stored error union keeps an inferred `let` type.
2. **Catch binding.** `catch error why { }` or `catch |why| { }`?
   *Recommended: `catch error why`.* `error` is already a keyword, so there is
   no clash with a fallback value such as `catch Point { x: 0 }`.
3. **`comptime`.** Keep, or spell `compile_time`? *Recommended: keep.* It is
   one concept, agents know it from Zig, and an underscore inside a keyword reads worse.
4. **`len`.** Keep `.len` or rename to `.length`? *Recommended: keep* (1764
   lines; every language reader knows it), but name library functions `length`.
5. **Trait names.** Equal/Ordered/Hashable/Iterable/Cleanup as in the table?
   *Recommended: yes.* The read test tied short and long names for Rust-trained
   readers, so the owner's rule decides. `Debug` and `Describe` both scored 0/2.
6. **Builtin namespaces.** Move flat builtins (`buffer_push`, `slab_*`,
   `allocator_*`) into `buffer.`, `slab.`, `allocator.`? *Recommended: yes*, in
   the same batch, so one call shape covers the language and `core:`.
7. **`dynamic` for runtime views.** Use the whole word rather than `dyn`?
   *Recommended: yes*; `dyn` read 2/2 only because readers know Rust.
8. **Order of work.** *Recommended:* one batch of name renames, then one grammar
   batch, each converting all code, SPEC and docs in one pull request.
