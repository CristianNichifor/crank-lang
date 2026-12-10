# Traits and closures design

Status: design only, no compiler change. Targets phase 3 in
[ROADMAP.md](../ROADMAP.md): collections need "K can be hashed and compared"
without a nominal policy per key type. Principles are from
[PRINCIPLES.md](PRINCIPLES.md) (branch `docs/principles`, not yet on `dev`).

## 1. What exists today

- **Generics are explicit comptime parameters.** `Parser` in `frontend.py`
  reads `comptime T: Type` / `comptime N: usize` parameters and
  `type_parameters` for data. `Lowerer.specialize` (`ir.py`) clones a function
  per `(name, comptime arguments)` as `name__ct_N`, capped at 256
  (`affine.MAX_SPECIALIZATIONS`, E183). `GenericData` (`generic_data.py`)
  elaborates data the same way. There is no argument inference
  ([GENERIC-FUNCTIONS.md](GENERIC-FUNCTIONS.md)).
- **`where` holds only affine integer constraints.** The parser stores
  `where` as a list of expressions in `attrs["constraints"]`;
  `affine.constraints` interprets them over `usize` comptime parameters
  (E181/E182 in `Checker`). No constraint on a `Type` parameter exists.
- **Generic bodies are checked late.** `Checker` lets `T` through arithmetic,
  ordering and negation (`ty.name in self.generics`); the truth is established
  when `Lowerer` re-runs `Checker` over the concrete program ("specialization
  checking" in `ir.py`). Errors appear at the instantiation, C++-template style.
- **Key policies are a one-off trait.** `keypolicy P(K) { hash: f, equal: g }`
  ([KEY-POLICIES.md](KEY-POLICIES.md)): `key_policies.check_call` tags
  `key_hash(P,k)` with `key_policy_operation`, and `key_policies.lower_call`,
  called from `Lowerer.node` after substitution, rewrites it into an ordinary
  direct call. No function pointer or vtable. `validate_effects` bans
  allocation, I/O and capabilities in policy call graphs.
- **No function values.** There is no function type, and `direct_wasm*.py`
  emits no table or `call_indirect`. Calls are direct on every backend
  (`backend.py` `call`, UFCS through `Checker.call_parts`).
- `==` is built-in structural equality
  ([STRUCTURAL-EQUALITY-LOWERING.md](STRUCTURAL-EQUALITY-LOWERING.md)); ordering
  operators accept numbers only.

Traits generalise the key-policy mechanism: tag at check time, rewrite to a
direct call at specialisation. Backends see nothing new for static dispatch.

## 2. Traits

### 2.1 Syntax

```
export trait Hash { fn hash(self: ref Self) -> u64 }
export trait Eq   { fn eq(self: ref Self, other: ref Self) -> bool }
export enum Ordering { Less, Equal, Greater }
export trait Ord: Eq {                              // supertrait
    fn cmp(self: ref Self, other: ref Self) -> Ordering
    fn lt(self: ref Self, other: ref Self) -> bool {  // default method
        match self.cmp(other) { Ordering.Less() { return true } _ { return false } }
    }
}
trait Default { fn make() -> Self }                 // associated function

type UserId { raw: u32 }
impl Hash for UserId { fn hash(self: ref UserId) -> u64 { return self.raw as u64 } }
impl Eq for UserId = derive                         // built-in structural ==

impl(comptime T: Type) Eq for Box(T) where T: Eq {  // generic impl
    fn eq(self: ref Box(T), other: ref Box(T)) -> bool { return self.value.eq(other.value) }
}

fn index_of(comptime T: Type, items: []T, wanted: ref T) -> !usize where T: Eq {
    mut i: usize = 0
    for item in items { if item.eq(wanted) { return i }  i += 1 }
    return fail("not found")
}
```

- `trait`, `impl`, `dyn` and `Self` become keywords (the keyword set in
  `frontend.py`). Receivers are ordinary parameters with the existing modes
  (`ref`, `mut`, by value); there is no implicit `self`.
- **Bounds** go in the existing `where` list: `where T: Hash + Eq, N > 0`. An
  entry of the form `Name ":" Trait ("+" Trait)*` is a bound; anything else
  stays an affine constraint. `:` is not a binary operator, so the split is
  one token of lookahead in the `where` loop of `Parser`.
- **Calls** are `x.eq(y)` through the existing UFCS path, or the qualified
  `Eq.eq(x, y)` when two traits in scope share a method name (E224).
  Associated functions are always qualified with the type: `Default.make(T)`.
- **Type parameters instead of associated types.** `trait Iterator(comptime Item:
  Type) { fn next(self: mut Self) -> !Item }`. Coherence (2.3) allows one impl
  per `(trait, Self)` whatever the arguments, so `Item` is determined by
  `Self` exactly as an associated type would be, with no projection syntax
  (`T::Item`) to add to `Ty`. A bound names it: `where I: Iterator(u8)`.
  Associated constants are deferred until a library needs one.
- **Data bounds:** `type Map(comptime K: Type, comptime V: Type) where K: Hash +
  Eq`, checked by `GenericData` at each application.

### 2.2 Checking rules

1. A trait method signature may use `Self`, the trait's parameters, `!T`
   results and `using C`. An impl must match it exactly after substituting
   `Self`: same modes, same result, same `using` (E221). An impl may not add
   an error result or a capability the trait does not declare.
2. An impl provides every method without a default and nothing extra (E222).
   Default bodies are checked once against `Self: Trait` and specialised per
   impl like any generic function.
3. **Bounded bodies are checked at the definition.** For a parameter with a
   bound, the checker resolves methods from the bound set and no longer admits
   it to the `self.generics` operator escapes: arithmetic, ordering and
   negation on a bounded `T` are rejected (E225) unless a bound provides
   them. Unbounded parameters keep today's late checking, so existing code is
   unchanged. The concrete re-check in `Lowerer` stays as a backstop.
4. A call site must prove every bound for its concrete or symbolic argument
   (E223, naming the missing impl; hint names the caller's `where` when the
   argument is itself a parameter). Bound checking sits next to the affine
   proof in the `Checker` call path that reports E181.
5. Supertraits: `T: Ord` implies `T: Eq`; `impl Ord for X` requires
   `impl Eq for X` (E223).
6. `= derive` is accepted only for `Eq` (and later `Hash`) on types whose
   fields all implement the trait; it lowers to the existing structural
   equality, so derived `Eq` adds no code path.

New diagnostics (provisional numbers; E220-E239 are unused today):

| Code | Message |
| --- | --- |
| E220 | Malformed trait or impl declaration; unknown trait |
| E221 | Impl method does not match the trait signature |
| E222 | Impl is missing a required method / has a method the trait lacks |
| E223 | `T` does not implement `Trait` (bound, supertrait or derive field) |
| E224 | Ambiguous method: qualify with the trait name |
| E225 | Operation on bounded parameter is not provided by its bounds |
| E226 | Conflicting impls of `Trait` for `Type` |
| E227 | Orphan impl: neither the trait nor the type is declared in this module |
| E228 | Trait is not object-safe / `dyn` needs an explicit `ref` or `mut` |
| E229 | Closure uses a local that is not in its capture list |
| E230 | Closure with borrowed captures escapes its scope |

### 2.3 Coherence and orphan rule

- At most one impl per `(trait, Self type constructor)` in a program (E226).
  Identity is the resolved declaration, as for generic data
  ([GENERIC-DATA-CONTRACT.md](GENERIC-DATA-CONTRACT.md)), not the spelling.
- A generic impl's head is one nominal constructor applied to distinct
  parameters (`Box(T)`, never `T` or `Box(i32)`). There are no blanket
  impls and no specialisation, so overlap cannot occur and no solver is
  needed; lookup is a dictionary keyed by `(trait, constructor)`.
- **Orphan rule:** an impl lives in the module that declares the trait or the
  module that declares the type (E227). Built-in types (`u32`, `str`,
  `Buffer(T)`) count as declared by `core`, so only the trait's module can
  implement for them. Adding an import can therefore never change which impl
  a call resolves to.
- Conservative: no foreign trait for a foreign type. Use a wrapper record or
  a key policy.

### 2.4 Operator traits and map/set keys

- `core.cmp` declares `Eq`, `Hash`, `Ord` with impls for integers, `bool`,
  `str` and `Text` (`hash_readonly`/`eq_readonly` already exist in
  `core/text.uni`).
- **No `Eq`, `Hash` or `Ord` for `f32`/`f64`.** IEEE 754 makes NaN unequal
  to itself, which breaks the reflexivity KEY-POLICIES.md requires. Float keys
  keep needing an explicit `keypolicy`; float `==` and `<` stay built in.
- **Operators do not call user code in this design.** `==` stays structural
  and `<` stays numeric; user ordering is `a.cmp(b)`. Operator overloading
  is a separate decision, recorded here as open.
- **Collections:** `core.key_map.Map(K,V,P)` keeps its policy. A built-in policy `TraitKey(K)`, valid when `K: Hash + Eq`, makes
  `key_hash(TraitKey(K), k)` lower to `K`'s `Hash.hash` in
  `key_policies.lower_call`. `core.map.Map(K,V)` becomes
  `key_map.Map(K,V,TraitKey(K))`. Traits give the canonical policy; nominal
  policies remain for alternatives (case-insensitive text, a NaN decision,
  seeded hashing from ROADMAP next action 1). `Hash`/`Eq` impls used as keys
  obey the existing `validate_effects` ban on allocation, I/O and capabilities.
- The laws (equal keys hash equal, total order) stay the implementer's
  obligation. Breaking one gives wrong lookups, never memory unsafety.

### 2.5 Dynamic dispatch (opt-in)

```
trait Shape { fn area(self: ref Self) -> i64 }
fn total(shapes: []ref dyn Shape) -> i64 {
    mut sum: i64 = 0
    for s in shapes { sum += s.area() }     // indirect call
    return sum
}
let c = Circle { r: 3 }
let view = dyn(Shape, ref c)                // the only way to make one
```

- `dyn Trait` appears only as `ref dyn Trait` or `mut dyn Trait`: a two-word
  view (data address, vtable address) with the borrow origin of its operand,
  so the existing origin analysis (`origins.py`) keeps it from outliving the
  value. There is no implicit coercion; `dyn(...)` and the `dyn` in the type
  are the visible cost. An owning `dyn` needs an allocation and is deferred
  ([ALLOCATION-DOMAINS-DESIGN.md](ALLOCATION-DOMAINS-DESIGN.md)).
- **Object safety (E228):** no comptime parameters on methods, `Self` only as
  the `ref`/`mut` receiver, no associated functions, no by-value `Self`.
- **Effects:** the trait signature is the contract (rule 1), so a `dyn` call
  may fail or use a capability only where the signature says. For effects
  outside signatures (allocation), `function_effects.py` takes the union
  over every impl coerced with `dyn(Trait, ...)` in the whole program. That is
  conservative and closed-world; separately compiled plugins are out of scope.

### 2.6 Lowering

Static dispatch is rewritten before any backend runs:

| Step | Where | What |
| --- | --- | --- |
| Parse | `Parser.program`, `where` loop | `trait`/`impl` nodes; bounds in `attrs["bounds"]` |
| Resolve | `modules.py` | traits and impls are module items; impl table built after resolution |
| Check | new `traits.py`, called from `Checker` as `key_policies` is | rules 1-6; method calls tagged `trait_operation` |
| Specialise | `Lowerer.node` after `subst` | tagged call becomes a direct call to the impl function, itself specialised through `Lowerer.specialize` |
| Re-check, ownership, effects | unchanged | they see ordinary functions and calls |

- **Interpreter, native C, Clang Wasm, Direct Wasm (static):** no change. An
  impl method is a function named `Trait__Type__method`; a default method is
  a generic function over `Self`. Inlining is whatever clang and
  `wasm_inline.py` already do for direct calls.
- **Native C and Clang Wasm (dyn):** one `static const` struct of function
  pointers per `(trait, type)` pair that is actually coerced; the view is
  `struct { const void *data; const Trait_vt *vt; }`; a call is
  `v.vt->area(v.data)`. Thunks adapt `const void*` to the typed receiver.
- **Direct Wasm (dyn):** needs a function table, an element segment and
  `call_indirect` in `wasm_binary.py`/`wasm_code.py`; none exist today. The
  vtable is a data segment of table indices. All emitted only when a
  `dyn(...)` exists. `call_indirect` signature traps cannot fire because
  the checker fixes the signature per trait method.
- **Interpreter (dyn):** a pair of (borrowed value, impl dictionary) in
  `runtime.py`; the call looks the method up by name.

## 3. Closures and function values (follow-on)

```
fn each(items: []i32, f: ref impl Fn(i32) -> void) { for x in items { f(x) } }

mut sum: i64 = 0
each(items, ref fn [mut sum](x: i32) { sum += x as i64 })    // non-escaping

fn adder(k: i32) -> impl Fn(i32) -> i32 {
    return fn [copy k](x: i32) -> i32 { return x + k }        // escaping, owns k
}
fn apply(f: fn(i32) -> i32, x: i32) -> i32 { return f(x) }     // plain function value
```

- **Captures are always listed:** `[ref a, mut b, move c, copy d]`, `[]` for
  none. Using a local that is not listed is E229. The modes are the existing
  parameter modes, checked by the existing ownership rules: `move` needs an
  owner, `copy` a copyable value, `mut` exclusive access for the closure's
  lifetime (the argument-overlap rule in SPEC "Static rules" applies to
  the closure and other arguments of the same call).
- **A closure is a record plus a function.** Each closure expression gets a
  unique anonymous record type holding its captures and an impl of the
  built-in `Fn(Args) -> R` (callable through `ref`), `FnMut` (through `mut`)
  or `FnOnce` (by value), chosen from how the body uses its captures. It
  lowers to an ordinary record and an ordinary function with the environment
  as first parameter, so all four backends already handle it.
- **Non-escaping is zero-cost.** `f: ref impl Fn(i32) -> void` is sugar for
  `comptime F: Type, f: ref F where F: Fn(i32) -> void`; the callee is
  specialised per closure type and the call is direct. A closure with `ref`
  or `mut` captures is a view: it carries the origins of its captures and
  cannot be returned or stored (E230), the same rule as other views.
- **`impl Trait` is the one place the type argument is inferred**, because a
  closure type cannot be named. This departs from "no argument inference" in
  GENERIC-FUNCTIONS.md and is limited to this form; `comptime T: Type`
  parameters stay explicit.
- **Escaping is explicit.** A closure with only `move`/`copy` captures is an
  owning value: it can be returned as `impl Fn(...)` (one concrete type,
  static dispatch), stored in a record field of generic type, and is
  destroyed after its last use like any owner. Type-erased storage is
  `ref dyn Fn(...)` (2.5) or, later, an owning `dyn` with a named allocator.
  No closure allocates implicitly.
- **Plain function values** `fn(A) -> R` are thin pointers to non-capturing
  functions without comptime parameters: a C function pointer, a Wasm table
  index. The type shows the indirect call. `using` and `!` are part of the
  type (`fn(i32) -> !i32 using IO`).
- **Errors and capabilities:** `try` inside a closure returns from the
  closure, never the enclosing function; the closure's result type must be
  `!T`. A closure that needs a capability says `using C` in its signature and
  the bound repeats it; it reads `context` from its caller, not from where it
  was created, as functions do today.

## 4. Interactions

- **Ownership and borrowing:** trait methods are functions; receivers use the
  existing modes and call-site `mut`. A trait does not say whether `Self` is
  copyable; a generic body treats bounded `T` as possibly owning (explicit
  `move`, no implicit copy), and the concrete re-check plus `ownership.py`
  run on every specialisation as now. A `Copy` marker bound is deferred.
- **Comptime generics:** bounds and affine constraints share `where`. Impl
  specialisations count against the same 256 limit (E183). Bounded parameters
  get definition-time errors; unbounded ones keep instantiation-time errors.
- **Errors and capabilities:** `!T` and `using C` are exact in trait
  signatures; an ignored result is rejected as usual. Key-position
  `Hash`/`Eq` must be capability-free (2.4).
- **Exports:** traits, `dyn` views and closures are not exportable; `module.h`
  keeps the scalar ABI. `extern "C"` callbacks are out of scope.
- **Incremental reuse:** impl tables feed the identities in
  `semantic_identity.py`; a new impl invalidates functions it can satisfy.

## 5. Comparison

| | Static dispatch | Body checked | Coherence | Dynamic | Closures |
| --- | --- | --- | --- | --- | --- |
| Crank (this) | specialisation, explicit `comptime T` | at definition when bounded | one impl, orphan rule, no blanket impls | `ref dyn T` via `dyn(...)` only | explicit capture list, no hidden allocation |
| Rust | monomorphisation, inferred | at definition | orphan rule + overlap check, blanket impls | `&dyn T`, implicit unsize coercion | inferred captures, `move` keyword |
| Zig | `comptime` duck typing | at instantiation | none (no traits) | hand-written vtables | none; function pointers + context |
| Go | GC-shape stenciling with dictionaries (some indirect calls) | at definition | structural, implicit satisfaction | interfaces, implicit, may allocate | implicit capture, escape analysis, GC |
| Swift | witness tables unless specialised | at definition | retroactive conformance allowed | `any P`, existential boxes | implicit capture, ARC |
| C++ | templates; concepts constrain | at instantiation (concepts check uses only) | ODR, no orphan rule | `virtual` in the object | explicit capture list `[&a, b]` |

Crank takes Rust's coherence and definition-time checking without blanket
impls or inference, Zig's guaranteed specialisation and C++'s capture lists.

## 6. Principles check

1. **Safety by default.** No safe program gains undefined behaviour: static
   calls are ordinary checked calls; a `dyn` view is a borrow tracked by
   origins and cannot dangle; vtables are compiler-built constants, so an
   indirect call never has a wrong signature; closures with borrowed captures
   cannot escape. Stated conservatism: the orphan rule, no blanket impls, no
   float `Eq`/`Hash`/`Ord`, bounded `T` treated as possibly owning,
   closed-world effect union for `dyn`. Trait laws are unproven; breaking one
   gives wrong answers, not unsafety.
2. **Proven checks cost nothing.** The design removes no runtime check, so it
   needs no new proof. Existing proofs (index, call-count sums) apply to
   specialised bodies unchanged because they run on concrete IR.
3. **One meaning, every backend.** Static dispatch is erased in `Lowerer`
   before any backend, so the four backends receive identical concrete IR.
   `dyn` and function values add one indirect-call IR operation that lands
   on all four backends in one PR, with differential fixtures (section 8)
   including trap parity inside a dynamically called method.
4. **Performance, measured.** Gate: the trait benchmark (section 7) must
   execute the same instruction count as its hand-monomorphised twin (0%
   delta allowed, native and Direct Wasm) and is compared with Rust generics,
   Zig comptime, C macros and Go generics in the competitor job. The `dyn`
   variant is compared with Rust `&dyn`, C function-pointer structs and Go
   interfaces. Expected weak spot: Direct Wasm `call_indirect`, which V8 does
   not inline; it will be reported with its cause, as the expressions gap is.
5. **Explicit over implicit.** Type arguments stay explicit except
   `impl Trait` for unnameable closure types (recorded departure). Dynamic
   dispatch needs `dyn` in the type and `dyn(...)` at creation. Captures,
   and whether each borrows, moves or copies, are written. Fallibility and
   capabilities are in trait signatures. Operators never call user code.
   Nothing here allocates.
6. **Zero cost when unused.** A program with no `trait`, `impl`, `dyn` or
   closure produces byte-identical C and Wasm: no vtable, no table section,
   no runtime support code. Vtables and the Wasm table are emitted per coerced
   pair only. Verified by `bench_changed.py --max-count-increase 1` (expected
   delta 0) on the existing programs and by an emitted-output equality test.
7. **Established standards.** Indirect calls use C function pointers under
   the C ABI and the WebAssembly `call_indirect`/table/element model
   (MVP features only). Float key exclusion follows IEEE 754 equality.
   Coherence is Rust's orphan rule in its simplest form.
8. **Measure and record.** The decisions that need numbers before they are
   final: specialise-always vs shared dictionaries, `TraitKey` vs nominal
   policy on word-count, and `dyn` cost on Direct Wasm. Each slice records
   counts in its PR and ROADMAP.md, including negative results. Rules and
   the coherence argument move to SPEC.md with slice 1.

## 7. Gating benchmark

`benchmarks/programs/trait-dispatch/`, registered in `benchmark_programs.py`:

- Input: N records `{id: u32, kind: u8, weight: i32}` from a seeded generator.
- Work: (a) generic insertion-merge sort `sort(T, mut items) where T: Ord` on
  `u32` and on the record; (b) `Map(UserId, u32)` counting through
  `TraitKey`; (c) `each`/`fold` over the records with non-escaping closures;
  (d) a `[]ref dyn Shape` sum over three impls chosen by `kind`.
- Twins: `trait-dispatch-manual.uni` with hand-written concrete functions and
  key policies for (a)-(c) and a `match` on an enum for (d); C, Rust, Go and
  Zig versions in their idiomatic generic form.
- Gates: (a)-(c) instruction counts equal to the manual twin on native and
  Direct Wasm; all existing programs unchanged under
  `bench_changed.py --base origin/dev --candidate HEAD --samples 1
  --max-count-increase 1`; (d) reported against the `match` twin and
  competitors, no fixed threshold until measured.

## 8. Test plan

- **Pass fixtures** (`tests/pass`, in `conformance.py`, all four backends):
  impl for built-in, record, enum and generic data; default and overridden
  methods; supertraits; generic impl with bound; associated function;
  parametrised trait; derived `Eq`; `TraitKey` map and set with owning `Text`
  keys (zero live allocations at exit); `dyn` slices; each closure capture
  mode; returned owning closure; function values.
- **Reject fixtures** (`tests/reject`): one per E220-E230, plus ownership
  cases (use after `move` capture, overlapping `mut` capture and argument,
  `dyn` view outliving its value, ignored `!T` from a trait method).
- **Differential:** extend `fuzz_differential.py` seeds with generated
  trait/impl pairs over scalar types; trap parity (overflow, index, `fail`)
  inside trait methods, `dyn` calls and closures.
- **Zero-cost:** emitted C and Direct Wasm bytes for existing examples
  identical before/after; static-trait program's IR equal to its manual twin
  modulo function names; `ir_verify.py` accepts the new indirect-call op.
- **Effects and reuse:** effect summaries for `dyn` calls; cache invalidation on a new impl.
- **Sanitizers:** native ASan/UBSan runs of the owning-key and closure fixtures.

## 9. Implementation plan

| # | Slice | Main files | Rough size |
| --- | --- | --- | --- |
| 1 | `trait`/`impl` parsing, bounds in `where`, impl table, coherence and orphan checks, E220-E227; static method calls lowered in `Lowerer.node`; SPEC text | `frontend.py`, new `traits.py`, `ir.py`, `modules.py` | 600-800 lines + fixtures |
| 2 | Default methods, supertraits, generic impls, parametrised traits, data bounds | `traits.py`, `generic_data.py` | 300-400 |
| 3 | `core.cmp` (`Eq`/`Hash`/`Ord`, derive), `TraitKey`, `core.map`/`core.set` over it; benchmark parts (a)-(b) and twins | `core/*.uni`, `key_policies.py`, `benchmark_programs.py` | 400 + benchmark |
| 4 | Incremental identities for impl tables | `semantic_identity.py`, `incremental_functions.py` | 150-250 |
| 5 | Function values and the indirect-call IR op on all four backends (C pointers, Wasm table + `call_indirect`, interpreter) | `ir.py`, `ir_verify.py`, `backend.py`, `wasm_binary.py`, `wasm_code.py`, `direct_wasm.py`, `runtime.py` | 500-700 |
| 6 | `ref dyn Trait`: object safety, vtables, effect union, E228; benchmark part (d) | `traits.py`, backends, `function_effects.py` | 400-500 |
| 7 | Closures: capture lists, anonymous records, `Fn`/`FnMut`/`FnOnce`, `impl Trait` parameters and results, E229-E230; benchmark part (c) | `frontend.py`, `traits.py`, `ownership.py`, `origins.py` | 600-800 |

Slices 1-4 are static only and touch no backend; slice 5 must land on four
backends at once. Each slice carries its fixtures and benchmark part.

Open: operator overloading (2.4); a `Copy` marker bound and associated
constants; owning `dyn` and erased closures with an explicit allocator;
whether shared (dictionary-passing) instances are needed to stay under the
256-specialisation limit, to be decided from measurements.
