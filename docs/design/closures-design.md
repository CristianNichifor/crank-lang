# Closures design

Status: slice 1 and the `mut` captures of slice 2 implemented (crank_lang/frontend/closures.py,
SPEC.md "Closures"); thin values to `ref fn` are specialised like literals
rather than passed through the two-word ABI. Slice 3 (escaping `own fn`) is
implemented with an arena-resident environment and literal-flow
devirtualisation (crank_lang/frontend/closures_escaping.py, section 3.4.1); its erased code word
(function table, C function pointer) and slice 4 are design. Builds on the non-capturing function values in
SPEC.md "Function values (slice 1)" and on TRAITS-DESIGN.md section 3
(`docs/design-traits`), whose capture lists and codes E229-E231 it keeps.
Section 8 is the slice plan.

## 1. Goals and constraints

- No implicit allocation: creating, passing or calling a closure costs no
  allocation; escaping storage names its allocator (owner decision,
  docs/reference/allocator-authority.md).
- One failure rule: every fallible operation is `try` at the line where it
  can fail, including the allocation of an escaping environment.
- Calls are qualified; a closure is called with ordinary call syntax `f(x)`
  on a local or parameter, never `value.method()`.
- Interpreter, native, Clang Wasm and Direct Wasm agree; programs without
  closures compile to byte-identical output.
- A non-escaping closure passed to a function costs the same executed
  instructions as the hand-inlined loop (count gate, section 7).

## 2. Syntax

```
fn each(items: []i32, f: ref fn(i32)) { for x in items { f(x) } }

let k: i32 = 3
mut total: i64 = 0
each(items, fn [copy k, ref limit](x: i32) { ... })         // slice 1
each(items, fn [mut total](x: i32) { total += x as i64 })   // slice 2
```

- A closure literal is `fn [captures](params) -> R { body }`. The types may be
  left out where the callee's `fn` type gives them, and `[]` when nothing is
  captured: `fn (a, b) { ... }`. Captures are always listed; using an unlisted enclosing local is E229.
- A capture is `mode name` with mode one of `ref`, `copy`, `mut`, `move`,
  the existing parameter modes with their existing checks.
- `fn(A) -> R` stays the thin, copyable, non-capturing value of slice 1.
- `ref fn(A) -> R` is a new parameter type: a borrowed callable. It accepts a
  closure literal or a thin function value. Being `ref`, it obeys the
  existing ref-parameter rules: it cannot be returned, stored in a field or
  outlive the call (that is what makes it non-escaping, with no new analysis).
- `own fn(A) -> R` is the escaping, owning callable (slice 3).

## 3. Decisions

### 3.1 Capture modes

| Mode | Meaning | Allowed in | Requirement |
| --- | --- | --- | --- |
| `copy x` | environment holds a copy taken at creation | all slices | `x` copyable |
| `ref x` | read-only borrow of the enclosing place | slice 1 | place live for the closure's life (E230) |
| `mut x` | exclusive borrow for the closure's life | slice 2 | no other access to `x` while the closure lives |
| `move x` | environment owns `x` | slice 3 (escaping) | `x` is an owner; source consumed |

Rejected: implicit capture inference (Rust, Go). Explicit lists keep the
cost and the borrow visible at the creation site and need no escape
analysis; they match the explicit-allocator rule.

### 3.2 Borrow checking of captures

- A closure literal passed as an argument is checked as if each capture were
  an extra argument of that call with the capture's mode. The existing
  argument-overlap rule (SPEC "Static rules") then rejects `each(mut v,
  fn [ref v](...) {...})` with no new rule.
- A closure value's origin set is the union of its captures' origins
  (TRAITS-DESIGN 3.1, E230). For `ref fn` parameters the origin is always
  live, because the closure dies when the call returns.
- Inside the body, `ref` and `copy` captures are read-only (`copy`
  captures are immutable bindings; mutation is `mut`), `mut` captures are
  places, `move` captures are owned fields of the environment.
- `try` inside a closure returns from the closure, never the enclosing
  function; the closure's result type is `E!T` to use it.

### 3.3 Representation and lowering

- **Non-escaping (`ref fn` with a literal argument): specialised.** The
  callee is specialised per closure literal, like a generic function with an
  inferred `comptime F: Type` (TRAITS-DESIGN "impl Trait is the one place
  the type argument is inferred"). The environment is a record in the
  caller's frame (Wasm: locals or the shadow stack only if a `ref` capture
  needs an address), the call `f(x)` is a direct call of the closure body
  with the environment as first parameter, and clang or the Direct Wasm
  inliner can inline it. Zero allocation, no indirect call. Specialisations
  have no limit on their number; a chain of them without end is E183.
- **Thin value to `ref fn`:** a thin `fn(A) -> R` argument is passed as a
  two-word value with a null environment through a per-function adapter;
  the callee is not specialised (the target is only known at run time).
- **Two-word value (`own fn` and erased `ref fn`, slices 2-3):**
  `{code, env}`: C `struct { R (*code)(void *, A); void *env; }`, Wasm two
  i32 (table slot, environment address), called with `call_indirect`.
  This is the planned shape in SPEC.md "Function values".

### 3.4 Escaping closures and allocation

- An escaping closure needs its environment outside the frame. It is created
  with an explicit allocator and is fallible:
  `let h = try closure_in(arena, fn [move buf, copy k](x: i32) -> i32 {...})`
  giving `own fn(i32) -> i32`. A literal with no allocator is a stray literal,
  E233.
- First escaping slice: arena authority only. The value stays two words; the
  arena frees the storage, and the closure's origin includes the arena, so
  E230 rejects any use after arena reset or destruction. A general allocator
  needs a third word (the allocator) or a header and is deferred.
- `copy` and `ref` captures own nothing; an environment with only those is
  trivially dropped.

### 3.4.1 Implemented lowering of `own fn`

The value is the {code, env} pair of 3.3 with the environment in the arena.
Lowering is still done on the checked source tree (`crank_lang/frontend/closures_escaping.py`),
so all four backends see ordinary records, enums, arena buffers, `match` and
direct calls and none has closure-specific code:

- Each `own fn` signature is an enum `ClosureFn_k` with one variant per closure
  literal of that signature. The tag is the code word. Each variant's payload
  is a `Buffer(ClosureEnv_n)` of one element reserved from the arena by
  `closure_in`, so the value is the tag plus one buffer handle whatever the
  environment's size, and the captures live in the arena that is charged.
- `closure_in` becomes `closure_make_n(mut space, captures...)`:
  `try arena_reserve(mut space, ClosureEnv_n, 1)`, push the captures, build the
  variant. Exhaustion fails at the creating `try` line; the charge is the
  arena's own (16-byte header plus the 16-byte-rounded record).
- Drop is the buffer's element drop: `move` captures drop exactly once, in
  capture order, when the value's last owner goes out of scope. Arena reset
  with a live environment is rejected statically (E230) as before.
- The full dispatcher `closure_call_k(f, args...)` matches the code word; each
  arm is a direct call of `closure_body_n(environment[0].captures..., args...)`.
- **Devirtualisation.** `literal_sets` is a whole-program flow pass over the
  probe-checked program: literal ids flow through `let` bindings, `move`,
  `try`, returns of named functions and `own fn` parameters of named
  functions (the union over every call site, to a fixpoint), and record
  fields keyed by record type and field name. Buffer elements, assigned
  locals, captures and anything inside a closure body are unknown. A wrong
  set costs speed only: the arms a narrowed dispatcher leaves out defer to
  the full dispatcher. A site reached by at most `DIRECT_LITERALS` (4) literals calls
  `closure_call_k_only_<ids>`, whose arms for those literals call the body
  directly and whose other arms (unreachable there) call the full dispatcher
  out of line; so one literal is a tag compare plus an inlinable direct call,
  a few are a compare chain. Other sites use the full dispatcher.
- A read-only `match borrow` of an arena-rooted enum is normalised to its
  owner in `crank_lang/semantics/arena_provenance.py`, like a read-only iteration binding; that is
  what lets a dispatcher take an arena-backed value by `ref`.
- Diagnostics: every stray closure literal (not an argument to a `ref fn`
  parameter and not the last argument of `closure_in`) is E233; E231 is only
  `closure_in` without an `Arena`.

**Two-word values (`feat/closures-env-ptr`).** A signature whose parameters
and result are scalars and whose captures are scalars or fixed arrays of them
is lowered to the record
`ClosureFn_k { code: fn(EnvPtr, P...) -> R, env: EnvPtr }`:

- `EnvPtr` is an internal type: an untyped address of the captures in the
  arena, no length or capacity, owning nothing. C `void *`-compatible pointer,
  Direct Wasm i32 address, interpreter element reference. Only synthesised
  code may name it or its intrinsics (E236).
- `closure_env_address(buffer)` is the address of element 0 of the
  environment buffer; `closure_env_read(env, ClosureEnv_n)` views it as the
  record (a type operand like `arena_reserve`'s).
- The code word is the function value of `closure_entry_n(env, args...)`, an
  adapter that reads the captures through the pointer and calls the lifted
  body: a Wasm table slot and `call_indirect` on Direct and Clang Wasm, a C
  function pointer natively, the callee in the interpreter.
- `closure_call_k` is the real indirect call. Sites reached by at most
  `DIRECT_LITERALS` literals (all of the signature's included) compare the
  code word with each literal's adapter and call it directly, falling back
  to the indirect call.
- The environment buffer is dropped when `closure_make_n` returns; its bytes
  stay in the arena until `arena_reset`, which E230 orders after every call.
  Nothing needs dropping because no capture owns anything.
- `crank_lang/semantics/arena_provenance.py` gives an `EnvPtr` the same storage leaf as a buffer, so
  it follows the arena through calls and containers and keeps the arena alive to
  the last use; as the pointer owns nothing, liveness decides at a reset.

Signatures with a non-scalar parameter, result or capture keep the enum of
environment buffers above: an owning capture needs a drop the code word cannot
reach yet (a second table entry per literal, or a drop word), and function
values pass only scalars (E711). A closure still cannot own a closure of its
own signature (E232).

### 3.5 Drop

The environment drops its `move` captures exactly once, at the closure's
last use, in capture-list order, like a record's fields. `own fn` is an
owner: it moves, cannot be copied, and its drop runs the environment's drop
(an adapter stored beside the code in the table slot). `ref fn` never drops.

### 3.6 Tasks

`spawn` keeps taking a named call (DESIGN-ORDER resolution 7). Spawning a
closure is a later slice: every capture must pass the task sendability rule
(E230 plus the type table), `ref`/`mut` captures must outlive the
`task_scope`, and arena-backed environments follow the thread-affinity rule.

### 3.7 C and exports

Closures do not cross the C boundary and are not exportable; `module.h`
keeps the scalar ABI.

## 4. Comparison

| | Rust | Zig | Go | Odin | Crank |
| --- | --- | --- | --- | --- | --- |
| Captures | inferred (`move` keyword for all) | none (no closures; context struct by hand) | inferred, by reference | none (procs; explicit `rawptr` data) | explicit list, per-capture mode |
| Non-escaping cost | monomorphised `impl Fn`, inlined | by hand | heap unless escape analysis proves stack | by hand | specialised, inlined, stack environment |
| Escaping | `Box<dyn Fn>` (global allocator, implicit) | by hand with an allocator | GC heap, implicit | by hand, `context.allocator` | `try closure_in(arena, ...)`, explicit |
| Borrow check of captures | yes | n/a | no | no | yes, as call arguments (overlap rule, E230) |
| Failure on allocation | abort | error union | panic | allocator error | `try` at the creation line |

Crank takes Rust's static specialisation for the cheap case and Zig's
explicit allocator for the escaping case, with captures as visible as Odin's
hand-written context but checked.

## 5. Diagnostics

The task brief suggested E716-E719; they are taken (DESIGN-ORDER registry:
E715-E716 target file variants, E717-E718 tests, E719 deprecation). Closures
belong to the D1 range E220-E239, where E229-E231 already name them.

| Code | Meaning | Status |
| --- | --- | --- |
| E229 | closure uses a local not in its capture list | existing (D1) |
| E230 | closure outlives a capture's origin | existing (D1) |
| E231 | `closure_in` without an `Arena` (escaping environments are arena-backed) | existing (D1) |
| E232 | capture mode not available here (`mut`/`move` before their slice, `copy` of an owner) | proposed |
| E233 | closure literal outside a `ref fn` argument or the last argument of `closure_in` (every stray literal) | implemented |
| E234 | closure parameters or result do not match the `fn` type | proposed |
| E235 | malformed capture list (duplicate, unknown name, capture of a global) | proposed |

## 6. Interactions

- Effects: a closure body's effects and allocator summary join those of the
  function that calls it (crank_lang/semantics/function_effects.py treats the specialised call as
  a direct call).
- Incremental reuse: each closure literal's identity is its enclosing
  function plus its index; it is part of the enclosing function's semantic
  identity.
- Generic functions: a template with comptime `Type` parameters is
  specialised per literal and per concrete type, so every copy is
  monomorphic. A generic function that passes a literal on, or calls such
  a template, is copied per concrete type in the same way, so a named
  function given for `fn(T)` is checked in each copy. Templates with
  comptime `usize` parameters are rejected with E233 for now.
- Diagnostics: an error inside a copy is reported once, under the user's
  function name (`each`, `closure in main`), never a generated name.

## 7. Benchmark and gate

`benchmarks/closures/main.crk`: `each(items, fn [copy k, ref acc_limit] ...)`
summing a large slice, against the same loop written by hand in one program,
both printed. Gate: `python3 tools/bench/bench_changed.py --base origin/dev --candidate
HEAD --samples 1 --exclude-suites config-arena --max-count-increase 1`;
acceptance is executed instructions of the closure loop within 1% of the
hand-inlined loop on native, Clang Wasm and Direct Wasm (instruction counts,
`tools/profiling/wasm_instruction_profile.py` for Direct Wasm).

### 7.1 Two-word lowering: benchmark comparison plan

The standard gate (section 7 command, with --suites config-arena run
separately) exited 0 on a80e488; this three-way comparison itself is still
not run. Compare three builds of the same programs:

- A: `feat/closures-escaping` 9ee240a, inline environments (enum of
  environments).
- B: `feat/closures-two-word`, arena environment, devirtualisation disabled
  (`DIRECT_LITERALS = 0`).
- C: `feat/closures-two-word` 8adf685 (enum of arena buffers, tag dispatch).
- D: `feat/closures-env-ptr` (two-word {code, env} for scalar signatures,
  indirect full dispatch, code-word compare on devirtualised sites).

Programs, all in `benchmarks/closures-escaping/` and all accepted by A, B
and C with the same checksum on the interpreter:

- `main.crk` (`direct`, `through_closure`): one literal reaches the site,
  the devirtualised case.
- `dispatch.crk` (`direct_many`, `through_many`): nine literals reach one
  site, the full dispatcher, against the same bodies behind a branch.
- `moves.crk` (`moves`): a signature whose largest environment is 256 bytes,
  moved twice per round; recursion depth equals `rounds`, so profile with
  `rounds <= 10000`.

Metrics, per backend (native, Clang Wasm, Direct Wasm; interpreter for
parity only):

1. Executed instructions of the call loop (native: `perf stat -e
   instructions:u` through `crank_lang/tooling/native_instruction_profile.py`; Direct Wasm:
   `tools/profiling/wasm_instruction_profile.py`). Acceptance: C within 1% of A on the
   one-literal program; C no worse than A by more than 5% on the 8-literal
   program. D: within 1% of C on the one-literal program; on the 8-literal
   program report D against C (indirect call against tag `match`).
2. Bytes copied when a closure moves (value size): emitted C
   `sizeof(ClosureFn_k)` and the copy bytes counted by the gate
   (`--max-count-increase 1` with copy bytes weighed). Expect C below A
   whenever the largest environment exceeds the buffer handle.
3. Arena bytes and `live_allocations()`: C adds one carve per creation
   (16-byte header); report it next to A, where nothing was carved.
4. Code size: `.text` of the native binary and the Wasm code section; the
   `_only_` dispatchers must not grow it by more than 2% on the suite.

Command (to run after 23:00 Copenhagen):
`python3 tools/bench/bench_changed.py --base 9ee240a --candidate HEAD --samples 1
--exclude-suites config-arena --max-count-increase 1`, once with
`DIRECT_LITERALS` patched to 0 for B; for D against C,
`python3 tools/bench/bench_changed.py --base 8adf685 --candidate HEAD --samples 1
--exclude-suites config-arena --max-count-increase 1` on `feat/closures-env-ptr`.
Record each number with its command and artifact path. Under D all three
programs take the two-word form (`moves.crk`'s 256-byte array capture
included), so metric 2 is two words against C's tag plus buffer handle.

Smoke parity only (not a benchmark), 2026-12-10: `./crank run
[--backend native|wasm|direct-wasm] benchmarks/closures-escaping/dispatch.crk`
prints `checksum 276891` on all four backends under D, as under C; the
interpreter reports 43686 steps under D against 48528 under C (C from a
`git archive 8adf685` export).

## 8. Slices

1. Non-escaping literals with `ref`/`copy` captures passed to `ref fn`
   parameters; specialised, all four backends, E229, E232-E235, benchmark.
2. `mut` captures; thin values to `ref fn` through the two-word ABI.
3. Escaping `own fn` with `move` captures and `closure_in(arena, ...)`
   (E230, E231), drop of the environment.
4. Spawning closures (section 3.6).
