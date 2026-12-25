# Final syntax: one readable form for Crank 1.0 (decided)

Status: partly built.

- Built: the names of section 3 (#211, #214), named traps in tests, `Hash` from fields (#260) and
  runtime views (#256), which are spelled `ref dyn Writer` and not `ref dynamic Writer`.
- Not built: `keeps` for a callback that C retains.

The owner decided these forms on 2026-12-17. SPEC.md states the syntax of today. Inputs:
[SPEC.md](../../SPEC.md), the [agent quick reference](../reference/agent-quick-reference.md),
[syntax ergonomics](syntax-ergonomics.md) (approved 2026-12-12), the [core depth
design](core-depth-design.md), a naming audit of `base/` and `core/`, and a read test in which fresh
haiku and sonnet readers explained unseen snippets.

## 1. Principles

1. **The naming rule.** Frequent, short, already-learned symbols and keywords stay;
   abbreviated, jargon, ambiguous or colliding library names become words.
   Stay: `E!T`, `..`, `..=`, `->`, `fn`, `let`, `mut`, `ref`, `move`, `own`, `comptime`,
   `impl`, `pub`. Become words: `Eq`, `Ord`, `Iter`, `Drop`, `DirCap`, `ByteBuf`, `Span`.
2. One obvious form for each thing; the old form is deleted, not deprecated (before 1.0).
3. Calls are plain or qualified: `f(x)`, `module.f(x)`, `Trait.method(x)`; no `x.f()`.
4. Nothing hidden: allocators, access tokens and `ref`/`mut`/`move` are written at the call.
5. `if` and `match` are statements; no attributes, no macros.
6. Libraries are layered `base:` (language), `core:` (portable library), `vendor:` (outside code).
7. Names are settled once, in one batch, and not reopened.

## 2. Tour

### Modules and imports

```crk
import "core:text"              // a bundled module, used as text.f(...)
import "core:fs"                // bundled file-system module
import shapes.{area, Point}     // a project file, by selection
```

### Constants and variables

```crk
pub const PAGE_SIZE: usize = 4096

let limit = 10          // immutable
mut total: u32 = 0      // mutable
```

### Functions and parameters

```crk
type Counter { hits: i32 }

fn bump(counter: mut Counter, by: i32) { counter.hits += by }
fn hits(counter: ref Counter) -> i32 { return counter.hits }
fn keep(items: mut Buffer(Counter), counter: Counter) -> mem.Error!void {
    try buffer.push(mut items, move counter)
}
```

The mode is written on the parameter and again at the call: `bump(mut c, 2)`.

### Records

```crk
pub type User { name: Buffer(u8), private id: u64, age: u16 }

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
pub distinct type UserId = u64 { wrap, unwrap }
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

impl Shape for Square {
    fn area(self: ref Self) -> f64 { return self.side * self.side }
}

type Point { x: i32, y: i32 }
impl Equal for Point from fields          // field by field
impl Hash for Point from fields

fn log_line(out: ref dynamic Writer, line: []u8) -> io.Error!void {   // built as `ref dyn Writer`
    try Writer.write(out, line)
}
```

`a == b` means `Equal.equal(a, b)`; `dynamic Writer` is a runtime view.

### Errors

```crk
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

fn parse_or_report(bytes: []u8) -> ParseError!u32 {
    let value = parse(bytes) catch |why| {
        print("failed:", error_name(why))
        fail why
    }
    return value
}
```

`try` passes the error up, `x catch fallback` replaces it, `catch |why| { }`
handles it. `E!void` succeeds at the end of the function.

### Control flow

```crk
fn classify(byte: u8) -> u8 {
    match byte {
        '0'..='9' { return 1 }
        'a'..='z', 'A'..='Z' { return 2 }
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
    let part: []u32 = view(values)[1..3]
    assert_equal(part.len, 2)
}
```

### Cleanup: defer, Cleanup, MustConsume

```crk
import "base:cleanup"
import "core:dir"
import "core:fs"
import "core:path"

type Lock { id: u32 }

impl cleanup.Cleanup for Lock {
    fn cleanup(self: mut Self) { release(self.id) }
}

fn save(folder: ref DirectoryAccess, name: ref path.Path, data: []u8) -> fs.Error!void {
    mut output = try dir.create(ref folder, ref name)
    defer fs.discard(move output)          // FileAccess is MustConsume
    try fs.write(mut output, data)
}
```

### Capabilities (access tokens)

```crk
import "core:io"

fn greet() using IO -> io.Error!void { try io.write_all("hello\n") }

fn main(host: Host) -> io.Error!void {
    with IO = stdio(host) { try greet() }
}
```

`Host` is the only authority; `host.files` is a `DirectoryAccess`.

### Tasks

```crk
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
```

### Unsafe and C

```crk
import "base:ptr"

extern "C" fn strlen(text: Ptr(c.Char)) -> usize;
extern "C" fn set_callback(callback: CFn(i32) -> void) -> void keeps callback;  // keeps: (not built)

export extern "C" fn checksum(data: []u8) -> u32 {
    mut sum: u32 = 0
    for byte in data { sum = int.wrapping_add(sum, byte as u32) }
    return sum
}
fn length_of(text: Ptr(c.Char)) -> usize { unsafe { return strlen(text) } }
```

### Tests, traps and doc comments

```crk
/// Returns the element at index; traps when it is out of bounds.
fn at(values: []i32, index: usize) -> i32 { return values[index] }

test "plain test" { assert_equal(1 + 1, 2) }

test "out of bounds traps" traps index_out_of_bounds {
    let values = [2]i32 { 1, 2 }
    print(at(view(values), 5))
}
```

## 3. Changes from today

Each change is one mechanical rewrite with no transition period. Language syntax
does not change; only library and builtin names do.

| Today | Final | Why | Breaking? |
| --- | --- | --- | --- |
| `Eq` (`eq`), `assert_eq` | `Equal` (`equal`), `assert_equal` | abbreviation; the owner's example of confusion | yes, tests and SPEC |
| `Ord` | `Ordered` (method `less`) | abbreviation; "Score is ordered" | yes, 76 lines |
| `Iter`, `IterMut` | `Iterable`, `MutableIterable` | "Iter" reads as a verb | yes, 78 lines |
| `Drop` / `drop` | `Cleanup` / `cleanup` | Rust jargon; matches the cleanup design | yes, 91 lines |
| `DirCap`, `FileCap`, `AnywhereCap` | `DirectoryAccess`, `FileAccess`, `AnywhereAccess` | "Cap" also means capacity | yes, 168 lines |
| `attenuate` | `restrict` | plain verb, same meaning | yes |
| `ByteBuf`, `core:bytebuf` | `ByteBuilder`, `core:byte_builder` | matches `TextBuilder` | yes |
| `Span` (three copies), `Part` | one `ByteRange` | jargon; one shared type | yes |
| `Cell`, `Order` (atomics) | `AtomicCell`, `MemoryOrder` | clash with sharing `Cell` and `Ordered` | yes |
| `seq_cst`, `acq_rel` | `sequentially_consistent`, `acquire_release` | abbreviations | yes |
| `load_le`, `store_le` | `load_little_endian`, `store_little_endian` | cryptic | yes |
| `buffer_push(...)`, `buffer_reserve(...)` | `buffer.push(...)`, `buffer.reserve(...)` | builtins follow the `module.f` rule | yes |
| `traps R004` | `traps index_out_of_bounds` | a code says nothing to a reader | yes, tests only |
| `ref any Writer` / `dyn` (design) | `ref dynamic Writer` | read test: `any` 0/2; `dyn` 2/2 only for Rust readers | built as `ref dyn Writer` (#256) |
| `E!T`, `E!void` | keep | frequent and short; `fails` is too verbose | no |
| `'0'..='9'`, `0..n`, `s[1..3]` | keep | frequent, short, learned | no |
| `catch \|why\| { }` | keep | reads "catch, as why"; no clash with `catch Point { x: 0 }` | no |
| `spawn tasks, f(x)` | keep | not a naming problem | no |
| `fn let mut ref move own comptime impl pub` | keep | frequent keywords | no |
| `Hash`, `MustConsume` | keep | one well-known word / already words | no |
| `mem`, `fs`, `ptr`, `Ptr`, `CFn`, `dir`, `stdio` | keep | short, learned, no collision | no |
| `len`, `os.args`, `os.env`, `sqrt`, `mul_wide`, `add_carry` | keep | short, universal | no |
| `->`, `fn [copy x](y)`, `'0'` literals, `"..."` as `[]u8` | keep | approved 2026-12-12 | no |
| `keeps cb`, `impl X for T from fields` (design) | keep | read test 2/2 and 4/4 | `from fields` built for `Equal` |

## 4. Decisions

1. **Error result spelling.** Keep `E!T` and `E!void` (owner, 2026-12-17): very frequent, so the short form beats `fails`.
2. **Catch binding.** Keep `catch |why| { }`; it reads aloud well enough.
3. **Match ranges.** Keep `'0'..='9'`; no `through`.
4. **Keywords.** `fn let mut ref move own comptime impl pub` stay.
5. **`len`.** Keep; library functions named for a count use `length`.
6. **Trait names.** Equal, Ordered, Iterable, MutableIterable, Cleanup as in the table; `Hash` stays.
7. **Builtin namespaces.** Flat builtins (`buffer_push`, `slab_*`, `allocator_*`) move into `buffer.`, `slab.`, `allocator.`.
8. **Runtime views.** `ref dynamic Writer` (whole word, not `dyn`).
9. **Order of work.** One batch of name renames converting all code, SPEC and docs in one pull request; no grammar batch, since syntax is unchanged.
