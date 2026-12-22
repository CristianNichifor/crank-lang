# Borrowed dispatch

## A shared trait parameter

A function can accept different concrete records through one `ref dyn`
parameter. The caller chooses the receiver and lends it for the call.
This works on all four backends without build options.

```crk test
trait Scale { fn apply(self: ref Self, amount: i32) -> i32 }

type Product { factor: i32 }
type Offset { base: i32 }

impl Scale for Product {
    fn apply(self: ref Self, amount: i32) -> i32 { return self.factor * amount }
}
impl Scale for Offset {
    fn apply(self: ref Self, amount: i32) -> i32 { return self.base + amount }
}

fn evaluate(value: ref dyn Scale, n: i32) -> i32 {
    return Scale.apply(value, n)
}

test "one function, two receivers" {
    mut x = Product { factor: 7 }
    let y = Offset { base: 22 }
    let item: ref dyn Scale = dyn(Scale, ref x)
    assert_equal(evaluate(item, 3), 21)
    assert_equal(Scale.apply(item, 2), 14)
    x.factor += 1
    assert_equal(evaluate(dyn(Scale, ref x), 3), 24)
    assert_equal(evaluate(dyn(Scale, ref y), 3), 25)
}
```

[Runtime selection](../../tests/pass/dyn-view.crk) also works when input
determines which record reaches the same function body. A view can be
forwarded to another parameter of the same type. A shared view can
also satisfy a [supertrait parameter](../../tests/pass/dyn-upcast.crk).
Use a named record or a stable field of a plain record as a receiver.
A [projected receiver](../../tests/pass/dyn-projection.crk) retains the
loan of its enclosing record. A call may borrow
[several independent receivers](../../tests/pass/dyn-multiple.crk).
Bind other shared argument expressions first. A callback literal
for a `ref fn` parameter may use `copy` and `ref` captures. The same rules
apply when forwarding the callback through another function. An exclusive
view permits scalars and named plain records by value beside it.

Use an immutable local with an explicit `ref dyn` type to reuse a shared
view. A [typed copy](../../tests/pass/dyn-rebind.crk) may refer to a shared
local, parameter or a named record's shared field. Each copy keeps the
original storage read-only through its last use, including deferred calls.

A shared view may borrow a [named resource owner](../../tests/pass/dyn-owner.crk)
that meets the storable record rules and carries no views or capabilities.
The owner retains its buffer and cleanup obligations. Finish every read,
including deferred reads, before moving the owner. Borrow the record itself
when it owns storage. A projection through that owner is rejected.

## Returning a shared view

A function can lend a shared parameter to the caller. For example,
`fn lend(c: ref Counter) -> ref dyn Read { return dyn(Read, ref c) }`
borrows the caller's counter. Bind it with
`let item: ref dyn Read = lend(c)`. A matching shared parameter may also
be returned directly, as in
`fn forward(v: ref dyn Read) -> ref dyn Read { return v }`.
The [forwarding example](../../tests/pass/dyn-return.crk) writes to the
counter after the final read. A [branch](../../tests/pass/dyn-choice.crk)
may choose between different concrete record types. All candidate lenders
remain borrowed until the final use. A temporary lacks a stable lender
(E171). Returning a view of a local copy would outlive that copy (E713).

## Multiple methods and supertraits

Qualify each method with its declaring trait. A single shared receiver can
serve methods with different arguments and results.

```crk test
trait Count { fn get(self: ref Self) -> i32 }
trait Range: Count { fn contains(self: ref Self, n: i32) -> bool }

type Span { length: i32 }
impl Count for Span { fn get(self: ref Self) -> i32 { return self.length } }
impl Range for Span {
    fn contains(self: ref Self, n: i32) -> bool { return n >= 0 and n < self.length }
}

fn last_is_valid(s: ref dyn Range) -> bool {
    return Range.contains(s, Count.get(s) - 1)
}

test "shared receiver for both methods" {
    let span = Span { length: 5 }
    assert(last_is_valid(dyn(Range, ref span)))
}
```

The [diamond inheritance example](../../tests/pass/dyn-methods.crk)
calls `Shift.apply` and `Check.apply` on the same view. Each has a separate
typed entry. Their common parent contributes just one `Count.get` entry.

A view holds two words. The first borrows the receiver. The second holds
the code reference directly for a single method, or points to a static table
shared by every view of the same trait and record type. Parent methods come
first, followed by local methods in declaration order. Calling through the
view needs no allocation or type test.

Every method must be object-safe and require no capability. After the receiver,
pass scalars, [read-only slices of scalars](../../tests/pass/dyn-slice.crk)
or [records](../../tests/pass/dyn-record.crk) by value.
Each record must be a nonempty plain value. Each field must be public and
hold an integer, float, boolean or another such record. The caller evaluates
each argument once in source order, then passes its scalar leaves in
depth-first declaration order. In the [nested example](../../tests/pass/dyn-nested-record.crk),
the two `Mark` values travel separately on either side of `step`. A method taking or returning records can pass at most 998 scalars
after expansion, leaving room for the receiver and a typed result address.
A method may return a scalar, `void` or a nonempty plain record with
public scalar leaves, optionally wrapped in one or more typed errors.
In the [sensor example](../../tests/pass/dyn-record-result.crk), each reading
keeps its own values across later calls that change the sensor. A
[nested result](../../tests/pass/dyn-nested-result.crk) may contain repeated
records. Every level must be nonempty and concrete. [Specialized generic records](../../tests/fixtures/dyn-generic-abi.crk)
use the same layout rules. Private fields, embedded views and owners
are excluded from by-value record payloads. Handle each
layer with the usual `try` or `catch`. In the [fallible store example](../../tests/pass/dyn-fallible.crk),
`try Inspect.peek(s, offset)` propagates a `Write` error and leaves a
`Read!i32` for the caller to handle.

A shared view can also [lend a scalar or a slice](../../tests/pass/dyn-loan.crk).
In that example, `Read.tail(item)` lends a slice of the array and
`Read.current(item)` lends a reference to the bias. Wait until both
results have had their last use before changing the original record.
The method takes `ref Self` and no slice arguments. On a shared view,
[one typed error layer](../../tests/fixtures/dyn-typed-loan.crk) may
wrap a `ref T` or `[]T` result with scalar elements. Extracting the
success value preserves the receiver loan. On an
[exclusive view](../../tests/fixtures/dyn-mut-loan.crk), keep the direct
loan local and finish using it before mutating or forwarding the view.

A slot selects the same implementation as a direct call on the concrete
record. A matching override takes precedence over a default body, including
for inherited methods. A generic implementation is specialized for the
concrete receiver. [Generic functions](../../tests/fixtures/dyn-generic-views.crk)
can accept trait views alongside their other type parameters. The
trait itself must be known when the function is declared. A view cannot
be captured or sent to a task.

## Shared record fields

A record can hold a shared trait view alongside other fields.
Initialize the field from a named plain record. In the
[field example](../../tests/pass/dyn-field.crk), `make` returns a record
that borrows its caller's counter. Use `Read.get(slot.item)` to call a
method or pass `slot.item` to a matching shared parameter.

The [stored-view rules](stored-views.md) keep the counter read-only until
the last use of the record and its copies. Deferred calls count as uses.
A record borrowing a local counter cannot leave its function. Use `let v: ref dyn Read = slot.item` for a typed
shared copy. Untyped extraction is rejected. The copy extends the same loan.

## Exclusive receivers

A `mut dyn` parameter borrows a writable record for one call. Use `mut`
when creating the view, forwarding it or calling a method with a `mut Self`
receiver. Shared methods still take the view without `mut`.

To reuse the view across calls, give a `let` binding an explicit
`mut dyn` type. The binding holds exclusive access through its last use,
including deferred calls. Reading or modifying the receiver directly
during that loan is E172.

```crk test
trait Update {
    fn add(self: mut Self, delta: i32)
    fn get(self: ref Self) -> i32
}

type Count { value: i32 }

impl Update for Count {
    fn add(self: mut Self, delta: i32) { self.value += delta }
    fn get(self: ref Self) -> i32 { return self.value }
}

fn update(target: mut dyn Update, delta: i32) -> i32 {
    Update.add(mut target, delta)
    return Update.get(target)
}

fn forward(target: mut dyn Update, count: i32) -> i32 {
    return update(mut target, count * 2)
}

test "mutation reaches the original record" {
    mut x = Count { value: 3 }
    let target: mut dyn Update = dyn(Update, mut x)
    let result = forward(mut target, 3 - 1)
    assert_equal(result, 7)
    Update.add(mut target, 2)
    assert_equal(Update.get(target), 9)
    assert_equal(x.value, 9)
}
```

The [two-receiver example](../../tests/pass/dyn-mutable.crk) also calls
a shared method inherited from a parent trait. When creating or forwarding
an exclusive view, you can pass a [named record](../../tests/pass/dyn-nested-record.crk)
by value alongside it, including a nested record with public scalar leaves.
Bind the record before the call. If the receiver also supplies the argument,
make a separate copy with `let snapshot = value` before borrowing `mut value`.
Scalar names and literals can be combined with unary negation and the
arithmetic operators `+`, `-`, `*`, `/` and `%`. Bind calls and field reads
before the loan starts. Even in arithmetic, reading through a live alias
of the borrowed record is an error.

### Returning and storing exclusive views

A returned exclusive view must have one mutable lender. Scalar parameters
may appear on either side of it. A [nested reborrow](../../tests/fixtures/dyn-mut-return.crk)
temporarily suspends the parent's access. The parent becomes usable again
after the last child call, including calls scheduled by `defer`.

```crk test
trait Adjust { fn add(self: mut Self, n: i32) }
type Count { value: i32 }
impl Adjust for Count {
    fn add(self: mut Self, n: i32) { self.value += n }
}
fn lend(x: mut Count) -> mut dyn Adjust { return dyn(Adjust, mut x) }
fn forward(x: mut dyn Adjust) -> mut dyn Adjust { return x }

test "finish the child loan before using its parent" {
    mut n = Count { value: 1 }
    let parent: mut dyn Adjust = lend(mut n)
    let child: mut dyn Adjust = forward(mut parent)
    Adjust.add(mut child, 2)
    Adjust.add(mut parent, 4)
    assert_equal(n.value, 7)
}
```

A [local record](../../tests/pass/dyn-exclusive-field.crk) or
[generic record](../../tests/fixtures/dyn-exclusive-generic.crk) may store
an exclusive field. Initialize the record directly with `let` and forward
the field as `mut slot.item`. The record stays local and cannot be copied,
captured or returned. Its receiver stays exclusively borrowed through the
last use of the record.

## Selecting ordinary trait calls at build time

Use `crank build --borrowed-dispatch TRAIT=RECORD[,RECORD...]` to lower
selected trait calls through typed function values. Omit the option for
ordinary static calls. Repeat the flag for another trait. List all selected
plain records for a trait together. The source still uses ordinary trait calls.

### Command line

Build the [example](../../tests/fixtures/borrowed-dispatch-errors.crk)
for native and Clang Wasm, then build it again for Direct Wasm.

```sh
./crank build tests/fixtures/borrowed-dispatch-errors.crk --target both \
  --borrowed-dispatch Track=Counter,Ledger --build-facts -o outputs/track
./crank build tests/fixtures/borrowed-dispatch-errors.crk --target wasm \
  --wasm-backend direct --borrowed-dispatch Track=Counter,Ledger \
  --build-facts -o outputs/track-direct
node runtime/js/wasm-call.mjs outputs/track
node runtime/js/wasm-call.mjs outputs/track-direct
```

Selecting only `Track=Counter` leaves calls on `Ledger` static. The option
applies only to `build`. To select [two traits with a common parent](../../tests/fixtures/borrowed-dispatch-traits.crk),
pass each trait once.

```sh
./crank build tests/fixtures/borrowed-dispatch-traits.crk --target wasm \
  --wasm-backend direct --borrowed-dispatch Increase=Meter,Counter \
  --borrowed-dispatch Check=Meter --build-facts -o outputs/multi
node runtime/js/wasm-call.mjs outputs/multi
```

This prints `31`. Both selections inherit `Read.get` and share one indirect
caller for it. Each trait declares its own `apply` method. Those methods
have separate callers, preserving their different receiver modes and results.

With `--build-facts`, `build.json` records a single selection in
`borrowed_dispatch` as an object with `trait` and `records` fields.
Multiple selections produce an array of those objects in command-line order.

### Python API

The Python compiler API can lower ordinary trait calls through typed function
values. Pass a `BorrowedDispatch` selection or a nonempty tuple of selections
to `crank_lang.ir.ir.lower` or `lower_with_native_evidence`. Each trait may
appear once. Omitting the option keeps static dispatch. The
selection applies to one lowering of a checked program. It leaves the checker
available for another lowering.

Run this example from the repository root with Clang and Node on the path.
The [input program](../../tests/fixtures/borrowed-dispatch-errors.crk) uses
ordinary Crank trait calls, including a method that replaces its receiver and
then fails. The interpreter, native executable and both Wasm modules run the
same lowered program.

```python
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import BorrowedDispatch, lower

source = Path("tests/fixtures/borrowed-dispatch-errors.crk")
_, checker, diagnostics, _ = compile_path(source)
if diagnostics:
    raise ValueError(diagnostics)

selection = BorrowedDispatch("Track", ("Counter", "Ledger"))
ir = lower(checker, borrowed_dispatch=selection)
Interpreter(ir).run()
with TemporaryDirectory() as work:
    clang, direct = Path(work) / "clang", Path(work) / "direct"
    build(ir, clang)
    build_direct(ir, direct)
    subprocess.run([clang / host_target().program_name], check=True)
    for folder in (clang, direct):
        subprocess.run(["node", "runtime/js/wasm-call.mjs", folder], check=True)
```

The example prints the same results four times. Each run includes
`4294967299 108` for two successful writes, `Write.Negative` for a failed
write, and `-2 -3 5` for an inner failure, an outer failure and a nested
success. After `Write.Full`, the three zeroes show the state left by both
clear operations.

### Selection and limits

- Supply the checked trait name and a nonempty tuple of distinct plain
  record names. Each record must implement the trait. Calls for other
  records remain static.
- Each dispatchable slot has a shared indirect caller. This includes inherited
  methods and instantiated defaults. The selected implementation receives
  one address for the duration of a checked shared or mutable loan.
  A [shared receiver produced by an expression](../../tests/fixtures/borrowed-dispatch-temporary.crk)
  is evaluated once and held until the call returns.
- The receiver must be a plain concrete record. Other arguments pass by
  value and may be scalars or nonempty plain records with public scalar leaves.
  Results may be scalars, plain records with public scalar leaves, or void.
  Nested typed error results preserve each error boundary.
- A method with an addressable shared receiver can return `ref T`,
  `E!ref T`, `[]T`, or `E![]T`. The original source ownership checks
  govern how long the result can be used. Mutable reference results,
  borrowed results from exclusive receivers, secondary loans, and capabilities
  are unsupported. These signature rules apply to build-time selection.
  Source trait views retain the result rules described above.
- The source checker and ownership checks still apply. The mode introduces
  no stored trait objects, escaping loans or new source syntax.
- Check the diagnostics returned by `compile_path` before lowering. Ordinary
  lowering failures still raise `Fault`. Invalid Python argument types raise
  `TypeError` and unsupported selections raise `ValueError`.
