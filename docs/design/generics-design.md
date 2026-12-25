# Generics design: inference, integer parameters, dyn, closures, code size

Status: partly built.

- Built: inference of type arguments (#148) with `crank check --explain-generics`, function values,
  closures ([their own page](closures-design.md)), `ref dyn` and `mut dyn` with upcasts (#256 and
  later, [borrowed dispatch](../reference/borrowed-dispatch.md)), the refusal of endless copies E183
  in place of a fixed limit, and C callbacks.
- Not built: integer parameters on records and enums (G2), size warnings W360 and W361, merging
  equal bodies in Direct Wasm (S5), and an owning `dyn` (S9).

Written 2026-12-10. It completes the generics story that [generic
functions](../reference/generic-functions.md) and SPEC.md "Concrete generic data" start, and it sits
on top of the traits and closures design of the same day ("D1" below), which never reached `dev`;
SPEC.md "Static traits" is its result. Where D1 already decided a rule this document cites it and
does not restate it; where this document changes D1 it says so in section 9.

Sections are numbered G1-G6. Owner decisions that bind every section: one
failure rule (`try` on the line that can fail), calls are qualified (no
`value.method()`), allocators and capabilities are explicit arguments, names
carry no hidden intent.

## 1. What exists today

| Fact | Evidence |
| --- | --- |
| Functions take explicit `comptime T: Type` and bounded `comptime N: usize`; they are checked symbolically, specialised in typed IR and checked again | SPEC.md:69-71 |
| Comptime parameters precede runtime ones, are immutable, cannot be shadowed, and are erased from the call ABI | SPEC.md:74-76; crank_lang/frontend/frontend.py:1198-1199 |
| Integer arguments and array lengths are affine only (literals, parameters, `+`, `-`, multiply by constant); canonical forms decide shape equality | SPEC.md:78-84 |
| `where` holds integer comparisons only; unknown proofs are rejected (E181/E182) | SPEC.md:86-93; crank_lang/frontend/frontend.py:1859-1860, 1914 |
| Integer values are 0..2147483647; one array dimension is 0..1048576 | SPEC.md:95; crank_lang/semantics/affine.py:4-5 |
| Records and enums take `comptime T: Type` only; "inference, defaults and integer data parameters are deferred" | SPEC.md:760-762 |
| No limit on function specialisations or data instances; type arguments nest at most 64 levels (E183) | SPEC.md, "Copies without end"; crank_lang/frontend/instance_chains.py |
| Other E183 bounds: 64 storage levels, 4096-character display names | crank_lang/frontend/generic_data.py:10-11, 174-175, 207-208 |
| A specialisation is keyed by (name, comptime argument tuple) and reused, recursion included; it is created on demand at a call | crank_lang/ir/ir.py:157-165, 337; SPEC.md:99-100 |
| No argument inference | docs/reference/generic-functions.md:14; a missing argument is an arity error, crank_lang/frontend/frontend.py:1852 (E108) |
| `Type` values exist only as comptime call arguments | crank_lang/frontend/frontend.py:1495 (E130) |
| No function type, no function value, no indirect call: `rg "call_indirect|funcref" crank_lang/backends/direct_wasm/direct_wasm.py crank_lang/backends/direct_wasm/wasm_binary.py crank_lang/backends/direct_wasm/wasm_code.py` finds nothing | command run 2026-12-10 on origin/dev 3db5a65 |
| C imports reject callbacks, generics and function values | SPEC.md:728-729, 752; docs/reference/c-interop.md:85-88 |
| The count gate already prices an indirect call: `call_indirect` weighs 4 | ROADMAP.md:35 |

Not on `origin/dev` yet, designed elsewhere: traits, `ref dyn`, capture-list
closures and `fn` values (D1 sections 2.5, 3, 3.1; codes E220-E231);
C callbacks `CFn`/`c_fn` (`docs/design/interop-design.md` on `docs/design-interop`,
section 3; E215).

## 2. Goals

| Goal | How this design meets it |
| --- | --- |
| Faster than C, Rust, Go, Zig | Every generic is specialised; no dictionaries, no boxing (G5). Indirect calls exist only where `fn` or `dyn` is written in a type |
| Safety | Inference never changes which function runs (G1). Views and closures obey origins (D1 E230). No raw pointer or table index reaches safe code (G6) |
| Zero cost when unused | A program without `fn` values, `dyn` or closures emits no function table, no vtable and no thunk; its artifacts are byte-identical to today's (exit test in section 11) |
| Explicit allocators and capabilities | No rule here allocates. Owning erasure takes `mut allocator` and is `try` (G3.6, G4.5) |
| One failure rule | Creating a closure, a `fn` value or a `ref dyn` view cannot fail. `try` inside a closure body ends the closure, not the enclosing function |
| Qualified calls | Trait methods are called `Trait.method(value, ...)`; a field holding a function is bound to a name before it is called (G4.2) |
| No hidden intent | Inference is local and rewrites to the explicit form the user could have typed; `--explain-generics` prints it (G1.7) |

## G1. Type-argument inference

**Rule G1.1 (omission).** A call to a generic function either passes every
comptime argument or none. With none, the argument count equals the number
of runtime parameters and the checker infers the whole comptime block.
Passing some but not all is E108, as today.

```
fn index_of(comptime T: Type, items: []T, wanted: ref T) -> Missing!usize where T: Equal
let at = try search.index_of(i32, items, ref key)   // explicit, unchanged
let at = try search.index_of(items, ref key)        // T inferred from items
```

**Rule G1.2 (sources).** A comptime parameter is inferred only from the
types of the runtime arguments of that one call. Each argument is typed
without an expected type, then matched structurally against the declared
parameter type, left to right. The first match binds the parameter; every
later occurrence must be the identical type. No information flows from the
expected result type, a later statement, the function body, a default or a
trait impl search.

**Rule G1.3 (no conversion).** Matching is exact. An argument that binds
`T` is never widened, viewed, borrowed or coerced to make a match.

**Rule G1.4 (literals).** A numeric literal has no type of its own
(SPEC.md:63-64), so it binds nothing. After the other arguments bind `T`,
the literal is typed by `T`. If only literals mention `T`, the call is
E360; write the comptime arguments.

**Rule G1.5 (integers).** `comptime N: usize` is inferred only where the
parameter type uses bare `N` as an array length or as an integer argument of
a data application (`[N]T`, `Ring(T, N)`). A parameter type that mentions
`N` only inside an affine expression (`[N + 1]T`) infers nothing; `N` must
then be bound by another argument or the call is E360. The checker does not
solve equations.

**Rule G1.6 (what is never inferred).** Data constructors and type
positions stay explicit: `Box(i32) {value: 7}`, `Choice(i32).Value(7)`,
`let x: Box(i32)`. A nominal type is always spelled where it is made.
Trait impls are never chosen by inference: `T` is fixed first, then the
one coherent impl is looked up (D1 2.3). D1's `impl Trait` parameter (D1-5)
becomes an instance of G1.1 instead of a separate departure.

**Rule G1.7 (rewrite).** A successful inference rewrites the call to the
explicit form before `Lowerer.specialize` (crank_lang/ir/ir.py:157). The specialisation
key, incremental identities and every backend see the same
program as if the arguments had been typed. `crank check --explain-generics`
prints each rewritten call with file:line.

Diagnostics: E360 parameter not determined by the arguments; E361 two
arguments determine different values (names both arguments and both types).

Why local only. Whole-function or bidirectional inference makes an edit in
one statement change the type chosen in another, and makes checker time
depend on a solver. Rule G1.2 is one pass over the argument list, so the
cost per call is linear in the size of the parameter types.

## G2. Integer parameters

**Rule G2.1.** Records and enums accept `comptime N: usize` parameters after
or between type parameters, with `where` requirements:

```
type Ring(comptime T: Type, comptime N: usize) where N >= 1, N <= 65536 {
    items: [N]T,
    head: usize,
    count: usize,
}
fn push(comptime T: Type, comptime N: usize, ring: mut Ring(T, N), value: T) -> RingError!void
let r = Ring(u8, 256) { items: [0; 256], head: 0, count: 0 }
try ring.push(mut r, 7)                 // T = u8, N = 256 by G1.5
```

**Rule G2.2 (domain).** Integer parameters are `usize` only, with the
existing value range and affine expression language (SPEC.md:78-84, 95).
No `bool`, enum, string, float or record value parameters, and no general
compile-time execution: each would need a value-equality and mangling rule
that the affine canonical form already gives `usize` for free.

**Rule G2.3 (identity).** A data instance is keyed by its template and the
canonical form of every argument. Inside a generic function `Ring(T, N + N)`
and `Ring(T, 2 * N)` are the same type; at specialisation the key holds
concrete integers. Symbolic applications consume no instance slot, as today
(docs/reference/generic-functions.md:16).

**Rule G2.4 (requirements).** A template's `where` is proven at every
application with the existing prover (SPEC.md:86-93): symbolically inside a
generic body, concretely at each instance. Failure is E182.

**Rule G2.5 (layout).** `[N]T` inside a record is inline storage, as arrays
are today. The per-dimension limit (1048576 elements) and the 64-level
storage bound still apply and are rechecked per instance (E183).

**Rule G2.6 (size hygiene).** A function that uses `N` only as a runtime
value or a loop bound, never in a type, earns warning W360: take `[]T`
instead. One body then serves every length (G5.4).

## G3. Trait objects

D1 2.5 decides the surface: `ref dyn Trait` / `mut dyn Trait` views created
only by `dyn(Trait, ref value)`, object safety (E228), origin rule (E230).
This section fixes what D1 leaves open.

**Rule G3.1 (calls are qualified).** A dynamic call is written
`Shape.area(view)`; a static one `Shape.area(ref circle)`. The same
spelling serves both; the argument's type (`ref dyn Shape` or `ref Circle`)
shows which one is indirect.

**Rule G3.2 (view layout).** Two machine words: data address, vtable
address. Not nullable, not comparable, copyable when `ref`, exclusive when
`mut`.

**Rule G3.3 (vtable layout).** One read-only table per (trait, type) pair
that some `dyn(...)` in the program names. Contents: one code reference
per method, supertrait methods first, then the trait's own, each in
declaration order. A borrowed view needs nothing else, so the table holds
no size, alignment, destructor or type identity. Tables for pairs never
coerced are not emitted.

**Rule G3.4 (cost, stated).** Per call: one load of the code reference and
one indirect call; the callee is not inlined. Per view: two words. Per
(trait, type) pair: one table of `methods` words and, on native, one thunk
per method where the receiver type needs adapting. The count gate charges
`call_indirect` at 4 (ROADMAP.md:35). The compiler promises no
devirtualisation; a backend may do it.

**Rule G3.5 (limits).** One trait per view: `dyn A + B` is not a type;
declare a trait with both as supertraits. No downcast and no type identity
query. Converting `ref dyn Sub` to `ref dyn Super` is not in the first
slice (E228 names it). Trait methods with comptime parameters are not
callable through `dyn` (D1 E228).

**Rule G3.6 (owning erasure, deferred slice).** When it lands it is
`try dyn_in(Trait, mut allocator, move value)`: it allocates, so it is
`try` at that line and names its allocator (D1 E231; docs/design/memory-design.md D3).
Its vtable is a second table kind with size, alignment and destructor
ahead of the methods; borrowed views keep the lean table.

**Rule G3.7 (hand-written tables).** A record whose fields are `fn` values
(G4.1) is always available as a manual vtable when the state type is
known. `dyn` exists for the case that needs an erased data address, which
safe code cannot form by hand.

## G4. Function values and closures

D1 3 and 3.1 decide capture lists, the record-plus-function model, E229,
E230 and E231. Rules below complete them.

**Rule G4.1 (`fn` values).** `fn(A, B) -> R`, with `!` and `using C` as
part of the type, is one word: the address of a named, non-capturing
function without comptime parameters. It is made by naming the function
(`let f: fn(i32) -> i32 = math.double`). It is copyable, never null, has
no default value and no `==` (toolchains may merge identical bodies, so
equality would differ between backends; E363). A generic function is not a
value; write a named wrapper for the instance.

**Rule G4.2 (calling).** Only a local or parameter of function or closure
type is callable, as `f(x)`. A function stored in a field is bound first:
`let handler = table.on_error; handler(code)`. `table.on_error(code)`
stays reserved with the other `value.method()` forms (E295 on
`feat/collections`), so `a.b(c)` always means "function `b` of namespace
`a`".

**Rule G4.3 (closure value).** `fn [ref a, mut b, move c, copy d](x: i32) -> R { ... }`
evaluates to a value of a unique anonymous record type that holds exactly
the listed captures, in list order. **The environment is that value, and it
lives where the program puts it**: a local, a field of a generic record, an
array element, or arena/slab storage reached by the ordinary explicit
operations. There is no other environment storage. A closure with `[]`
has a zero-size environment and still has its own type; it converts to a
`fn` value only by being a named function instead.

**Rule G4.4 (passing).** Three forms, each with a visible cost:

| Parameter type | Dispatch | Size | Code |
| --- | --- | --- | --- |
| `f: ref impl Fn(i32) -> R` | direct, callee specialised per closure type (G1.1) | pointer to the environment | one callee body per closure |
| `f: ref dyn Fn(i32) -> R` | indirect | two words: environment address, code address | one callee body |
| `f: fn(i32) -> R` | indirect | one word | one callee body; no captures |

`ref dyn Fn` carries the code address in the view itself, not behind a
vtable: a single-method trait needs no table, which saves the load of G3.4.

**Rule G4.5 (no hidden allocation).** Creating, copying, moving, passing,
returning or calling a closure, a `fn` value or a `ref dyn` view allocates
nothing and cannot fail. Returning a closure returns its environment
record by value as `impl Fn(...)` (one concrete type). Owning erased
storage is G3.6 and nothing else.

**Rule G4.6 (receiver mode replaces three trait names).** There is one
callable trait, `Fn(Args) -> R`. How the callee may use the environment is
the mode already written on the parameter: `ref` (shared, may be called
repeatedly), `mut` (exclusive, may update captures), by value (consumed by
the one call; required when the body moves out of a `move` capture). A
closure whose body needs more than the mode grants is rejected at the
conversion (E362). This replaces D1's `Fn`/`FnMut`/`FnOnce` (section 9).

**Rule G4.7 (failure and capabilities).** `try` in a closure body returns
from the closure; its result type must then be `E!T` and the caller writes
`try f(x)`. A closure reads contexts from its caller and says `using C`
in its signature (D1 3). A closure cannot capture an allocator authority
by `move` or `copy`: authority cannot be stored (SPEC.md:842); it may be
captured `mut`, which E230 confines to the lender's scope.

**Rule G4.8 (no self reference).** A closure cannot name itself. Recursion
uses a named function.

## G5. Monomorphisation limits and code size

**Rule G5.1 (always specialise).** Every use of a type or integer parameter
is compiled for its concrete arguments. No dictionary passing, no shared
"shape" bodies (D1-4). Sharing is something the programmer asks for with
`[]T`, `fn` or `dyn`.

**Rule G5.2 (no budgets).** The number of function specialisations, data
instances and closure copies has no limit. A program pays for the code it asks
for, and a compiler needs more than the 256 of each that the first version
allowed (docs/status/completeness.md, section 6).

**Rule G5.3 (expansion).** Built, in crank_lang/frontend/instance_chains.py: a
type argument nests at most 64 levels, so a chain of specialisations with ever
larger types is E183 with the chain and the function that starts it. A chain of
copies that pass a new closure on ends after 64. The copies of such a chain are
made depth first, so a function that calls itself twice reaches the limit too.
Same-key recursion keeps reusing one instance.

**Rule G5.4 (report).** `crank build --generic-report <path>` writes JSON:
per template the instance count and, per instance, the argument tuple, the
requesting site, emitted bytes (C text for native and Clang Wasm,
code-section bytes for Direct Wasm) and whether the body was merged
(G5.5). W360 (G2.6) and W361 (a template whose instances exceed
`--generic-size-warning <bytes>`, default off) read the same data.

**Rule G5.5 (merging identical bodies).** After emission Direct Wasm
merges functions whose type and body bytes are identical; callers and table
entries are redirected. This is sound because function identity is not
observable (G4.1). Native and Clang Wasm leave merging to the toolchain;
no flag is promised. Merged or not, the specialisation budget counts
instances before merging.

**Rule G5.6 (demand).** Only instances reached from a root are created
(crank_lang/ir/ir.py:337 specialises at the call). Unused templates are still checked
symbolically (SPEC.md:72) and cost no code.

**Rule G5.7 (incremental).** Instance names stop depending on creation
order (`name__ct_<index>`, crank_lang/ir/ir.py:168-170) and become a hash of the
canonical argument tuple, so adding one instance does not rename the rest
or invalidate their emitted C.

## G6. Callbacks and C

docs/design/interop-design.md section 3 decides the boundary: `extern "C" fn` with a body,
`CFn(fn(...) -> R)`, `c_fn(name)`, user data through `MutPtr(Opaque)`,
E215, native only (E212). This section fixes how G3-G4 meet it.

**Rule G6.1 (two function types).** `fn(A) -> R` is the Crank convention:
it may carry a hidden context pointer and an error result (SPEC.md:515,
625). `CFn(fn(A) -> R)` is the C convention. They are different types
with no conversion in either direction. `c_fn` accepts only the name of an
`extern "C" fn`; a `fn` value, a closure, a `dyn` view or a generic
function is E215.

**Rule G6.2 (state crosses as user data, never as a closure).** The
environment is a named record in the caller's frame; its address is passed
as the C API's user-data argument inside `unsafe`, and the callback casts
it back:

```
type Count { seen: u64 }
extern "C" fn on_item(item: Ptr(Opaque), user: MutPtr(Opaque)) -> void {
    unsafe { let c = ptr_cast(user, Count); ptr_write(c, Count { seen: ptr_read(c).seen + 1 }) }
}
fn count_items(list: ref vendor_list.List) -> u64 {
    mut c = Count { seen: 0 }
    unsafe { vendor_list.for_each(list, c_fn(on_item), ptr_of(mut c)) }
    return c.seen
}
```

The trampoline is written by hand on purpose: it is the only place where
the lifetime of `c` depends on what C does with the pointer, and it sits
inside `unsafe`. The compiler generates no trampoline and stores no
environment for C.

**Rule G6.3 (generic code).** A callback for a generic algorithm is a named
`extern "C" fn` that calls the specialised Crank function. Comptime
parameters on the callback itself are E215.

**Rule G6.4 (errors).** A callback cannot return `E!T`; a fallible body
handles the failure and reports through its user data or a C status value.
A trap aborts (docs/design/interop-design.md section 3).

**Rule G6.5 (Wasm).** The function table that G4.1 and G3 need on the Wasm
backends is neither exported nor imported, and a table index never appears
in a public signature (SPEC.md:700 already keeps guest pointers out). A
host therefore cannot name or forge a Crank function value. Host-to-guest
calls remain exports. `vendor:` wrappers that need callbacks are native
only until the Component Model slice gives them a typed import.

## 8. Comparison

| | Inference | Integer parameters | Dynamic dispatch | Closures | Code-size control |
| --- | --- | --- | --- | --- | --- |
| Crank (this) | call arguments only, all-or-nothing, exact match | `usize`, affine, on functions and data | `ref dyn T` via `dyn(...)`; lean vtable; `dyn Fn` is two words with no table | capture list; environment is a value the program places | budgets, report, explicit `[]T`/`fn`/`dyn` |
| C | none (`_Generic`, macros) | array sizes in types, no parameters | hand-written tables of function pointers | none; function pointer plus `void*` | manual |
| Rust | bidirectional within a function body | const generics over integers, `bool`, `char` | `&dyn T`, implicit coercion | inferred captures; unique anonymous type; non-capturing closures coerce to `fn` pointers | monomorphise; programmer uses `dyn` or inner non-generic functions |
| Go | function arguments and constraints | none | interfaces, implicit, may allocate | implicit capture, escape analysis, GC | one body per shape, with dictionaries |
| Zig | none for explicit `comptime T`; `anytype` takes the argument's type | any comptime value | hand-written vtables | none; function pointer plus context | instantiation is memoised per argument tuple |
| Odin | `$T` in a parameter type binds from the argument | `$N` in array types | hand-written tables; no interfaces | procedure literals do not capture | manual; explicit procedure groups for overloads |
| C++ | template argument deduction, including return-type `auto` | non-type template parameters | `virtual`, pointer in the object | explicit capture list; `std::function` may allocate | `extern template`, linker folding |

Sources, fetched 2026-12-10 unless marked:

- Rust trait objects: "a pointer to an instance of a type `T`" and "a
  virtual method table ... which contains, for each method of `SomeTrait` and
  its supertraits that `T` implements, a pointer to `T`'s implementation".
  <https://doc.rust-lang.org/reference/types/trait-object.html>. The page
  does not list size, alignment or destructor entries; that Rust vtables
  carry them is from memory, **unverified**.
- Rust closures: "a unique, anonymous type that cannot be written out ...
  approximately equivalent to a struct which contains the captured values";
  "Non-async, non-capturing closures can be coerced to function pointers".
  <https://doc.rust-lang.org/reference/types/closure.html>
- Go: "The standard Go compiler ordinarily emits a single instantiation for
  every type argument with the same shape, where the shape is determined by
  properties of the type such as the size and the location of pointers that
  it contains." <https://go.dev/doc/faq> ("How are generics implemented in
  Go?"). The dictionary detail is from the Go 1.18 implementation proposal
  (<https://go.googlesource.com/proposal/+/refs/heads/master/design/generics-implementation-dictionaries-go1.18.md>),
  which returned HTTP 503 when fetched: **unverified**.
- Odin: "Unlike other languages, Odin provides the ability to explicitly
  overload procedures using procedure groups"; a count "can be a
  polymorphic parameter (`$N`)". <https://odin-lang.org/docs/overview/>.
  `$T` binding from arguments and non-capturing procedure literals: the
  fetch was truncated before those sections, **unverified**.
- Zig (<https://ziglang.org/documentation/master/>): the fetch was truncated
  before "Function Parameter Type Inference"; the Zig row is from memory,
  **unverified**.
- Rust const generics, Rust inference scope, the C and C++ rows, Go
  interfaces and closures: from memory, **unverified**.

What Crank takes and refuses. From Odin and Zig: explicit type parameters
as ordinary leading arguments, and binding them from the argument types
only. From Rust: closures as unique record types and static dispatch by
default, without inferred captures or implicit `dyn` coercion. From C and
Zig: user data beside a function pointer at the C boundary. Refused: Go's
shared shapes (an indirect call the source does not show), C++'s
`std::function` (allocation the source does not show), Rust's
body-wide inference (non-local).

## 9. Interaction with other designs

| Design | Interaction |
| --- | --- |
| Traits, `feat/traits-2` and D1 | **Amendments this document asks of D1:** (a) its examples call `item.equal(wanted)` and `s.area()`; under the owner's qualified-call decision they are `Equal.equal(item, wanted)` and `Shape.area(s)` (G3.1). (b) `Fn`/`FnMut`/`FnOnce` become one `Fn` with the receiver mode (G4.6). (c) D1-5's `impl Trait` exception is absorbed by G1.1. (d) `ref dyn Fn` has no vtable (G4.4). Bounds (`where T: Equal`) are checked after G1 fixes `T`; inference never searches impls |
| Memory, `docs/memory-design` | D3 (explicit allocator arguments) is why G3.6 takes `mut allocator` and why a closure cannot own authority (G4.7). D6/D7 (one failure rule) is why owning erasure is `try` at its line and nothing else in G3-G4 can fail. `--memory-limit` bounds data; vtables and the function table are static and outside it |
| Concurrency, `docs/concurrency-design` | `spawn` keeps taking a direct call to a named function (E301; docs/design/concurrency-design.md:139-142). A generic function is spawnable once G1/G5 resolve it to an instance (its decision 10). Closures, `fn` values and `dyn` views are not spawnable and not channel payloads until a later slice applies E230 and E304 to every capture |
| Collections, `feat/collections` | Calls stay `namespace.function(...)`; G1 removes the repeated type arguments (`map.get(mut m, key)` for `map.get(K, V, mut m, key)`). G4.2 keeps E295's reserved syntax unambiguous. G2 gives `base:` fixed-capacity containers (`Ring(T, N)`, inline small buffers) with no allocator. New library code puts comptime parameters first, then `allocator` (docs/design/memory-design.md D3 naming), then values |
| Handles, D2 | A `ref dyn` view or borrowing closure stored in a record makes it a view-carrying record (E245 rules). Ids and handles are ordinary type arguments |
| Interop, `docs/design-interop` | G6. No new code; E215 gains the cases in G6.1 and G6.3 |
| Module layout | `Fn` is a built-in trait of `base:`; nothing here needs the OS. Generic instances keep their template's defining module for visibility and authority (SPEC.md:552-553) |

## 10. Lowering per backend

| Feature | Interpreter | Native C | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- | --- |
| G1 inference | none: rewritten in the checker | none | none | none |
| G2 integer data parameters | none: instances are concrete before `crank_lang/interpreter/runtime.py` sees them | concrete structs, as generic data today | same C | concrete layouts, as today |
| `fn` value | reference to the function object | C function pointer of the exact lowered signature (context and error out-parameters included) | same C; clang emits the table | new: one funcref table, one element segment, `call_indirect` with the signature's type index; value is an `i32` index. Index 0 is a trapping stub so zeroed memory is not a valid function |
| `ref dyn Trait` | (borrowed value, impl dictionary) | `struct { const void *data; const Trait_vt *vt; }`, `static const` vtable, receiver thunks | same C | two `i32`: data address, address of a data-segment vtable of table indices |
| `ref dyn Fn` | (environment, function) | `struct { const void *env; R (*call)(const void*, A); }` | same C | two `i32`: environment address, table index |
| Closure, static | record plus function | record plus `static` function with the environment as first parameter | same C | record plus function; direct `call` |
| G5.5 merging | not applicable | toolchain | toolchain | new pass over finished function bodies |
| C callbacks | E212 | docs/design/interop-design.md section 3 | E212 | E212 |

Trap parity: a signature mismatch at `call_indirect` cannot occur because
the checker fixes one signature per `fn` type and per trait method; the
index-0 stub exists only for defence. Differential tests compare all four
backends on every fixture, as the standing rule requires (ROADMAP.md:57-60).

## 11. Slice plan

Each slice lands on four backends with differential fixtures and leaves
every existing benchmark's instruction count unchanged, checked with
`python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1`.

| # | Slice | Depends on | Measurable exit |
| --- | --- | --- | --- |
| S1 | G1 inference for `Type` parameters; E360, E361; `--explain-generics` | nothing | For every generic call in `core/` and `examples/`, the omitted form yields IR byte-identical to the explicit form (new test compares the lowered IR of both forms); checker time on the largest `applications/` program within 2% by `crank_lang/tooling/compiler_profile.py` |
| S2 | G5.2 flags, G5.3 chain diagnostic, G5.4 report, G5.7 stable names | nothing | Report totals equal the `__ct_` function count in emitted C for the fixture set; adding one instance to a fixture changes exactly one emitted C function (diff test) |
| S3 | G2 integer parameters on data, G1.5, W360 | S1 | `Ring(T, N)` benchmark: instruction count within 1% of a hand-written `RingU8_256` twin on native and Direct Wasm; zero allocations (`live_allocations`) |
| S4 | `fn` values, G4.1-G4.2; Direct Wasm table and `call_indirect` (D1 slice 5) | nothing | Programs without `fn` values: Wasm binaries byte-identical to base (no table section). Dispatch benchmark: native count within 1% of the C function-pointer twin |
| S5 | G5.5 Direct Wasm body merging | S2 | Code-section bytes do not grow on any benchmark; on a fixture with 16 layout-identical instances the section shrinks by at least 14 bodies; counts unchanged |
| S6 | `ref dyn Trait`, G3.1-G3.5 (D1 slice 6) | traits slices 1-2, S4 | Per-call cost = static call + one load + one indirect call, shown by `tools/profiling/wasm_instruction_profile.py` on a 1M-call loop; no vtable symbol in programs without `dyn(` |
| S7 | Closures, G4.3-G4.8, E362 (D1 slice 7) | traits slices 1-2, S1 | `each(items, ref fn [mut sum] ...)` executes the same instruction count as the hand-written loop on native and Direct Wasm; `crank_lang/tooling/alloc_profile.py` reports zero allocations for every closure fixture |
| S8 | G6 callback rules in E215; `qsort` fixture with user data | interop callbacks slice | Fixture passes on native; the other three backends report E212; the E215 negative fixtures cover each case of G6.1 and G6.3 |
| S9 | Owning erasure G3.6 | S6, S7, docs/design/memory-design.md D3 | Only if a library slice needs it; allocation count equals the number of `dyn_in` calls |

S1, S2 and S4 are independent and can start now. No estimate in this table
has been measured; every exit names the tool that will measure it.

## 12. Diagnostic codes

Block: **E360-E369, W360-W369, "generics"**, assigned by the coordinator on
2026-12-10. The registry in `docs/design/design-order.md` (branch
`docs/design-order`, section 3) predates that assignment and does not list
the block yet; this document does not edit the registry.

| Code | Meaning |
| --- | --- |
| E360 | comptime parameter not determined by the call's arguments; write the comptime arguments |
| E361 | two arguments determine different values for one comptime parameter |
| E362 | closure body needs more than the receiver mode grants (updates a capture through `ref`, or moves out of a capture when not passed by value) |
| E363 | operation not defined on a function value, closure or `dyn` view (`==`, ordering, hashing, zero value) |
| E364-E369 | reserved |
| W360 | integer parameter used only as a runtime value; take a slice |
| W361 | template instances exceed `--generic-size-warning` |

Reused, unchanged: E108 (partial comptime block), E180-E182 (integer
parameters), E183 (endless chains, G5.3), E215 (G6), E228-E231 (D1), E295
(G4.2), E301/E304 (concurrency).

## 13. Open questions for the owner

1. **Omission or placeholder (G1.1).** The alternative is a visible marker
   per inferred argument, `index_of(_, items, ref key)`. Recommendation:
   omission. The call is already qualified and the rewrite is printable
   (G1.7); a row of `_` adds length and no information.
2. **One `Fn` trait with receiver modes (G4.6)** instead of D1's
   `Fn`/`FnMut`/`FnOnce`. Recommendation: accept. It reuses the three
   modes the language already has and removes two names whose difference
   is not visible in the name.
3. **Default budgets (G5.2).** Answered: none. The counts are in
   docs/status/completeness.md, section 6.
4. **Upcasting `ref dyn Sub` to `ref dyn Super` (G3.5).** Recommendation:
   leave out until a library needs it; supertrait-first vtable layout
   (G3.3) keeps the single-supertrait case free to add later.
5. **Value parameters beyond `usize` (G2.2).** Recommendation: no. A
   `bool` or enum parameter is a second function or a runtime argument;
   neither needs a new identity rule.
6. **Registry.** Record E360-E369/W360-W369 for this design in
   docs/design/design-order.md section 3, and add it to the conflict table as the
   source of the D1 amendments in section 9.
