# Core depth: derive, dyn, unsafe aliasing and Wasm threads (design)

Status: partly built.

- Built: `impl TRAIT for T from fields` (#219, #260; SPEC.md "Static traits"), `ref dyn` and `mut
  dyn` (#256, #257; SPEC.md "Borrowed trait parameters"), the author contract of section 3 (SPEC.md
  "base:c types, pointers and callbacks"), and parallel tasks on [Wasm
  workers](../reference/wasm-workers.md) with their own command.
- Not built: an owning `dyn`, a checked shadow map of loans for raw pointers, `keeps` for a callback
  that C retains, and threads in ordinary Wasm builds.

Written 2026-12-17 for phase B (depth of the language core, which `base:`, `core:` and `vendor:` all
build on). "State" paragraphs describe that date.

It builds on decisions already written down and does not reopen them:
static traits with qualified calls (SPEC.md "Static traits"), runtime trait
views (docs/design/generics-design.md G3), the unsafe model
(docs/design/unsafe-model-design.md U1-U9, A1-A4), Wasm threads
(docs/design/concurrency-design.md 5.2, docs/design/shared-atomics-design.md)
and "compile-time values, no macros" (docs/design/language-direction.md,
section "What to refuse"). Rules that hold for every item below:

- **Layers.** `base:` is the freestanding runtime (no OS); `core:` is the
  standard library on `base:`; `vendor:` holds audited, content-pinned C
  or Wasm wrappers, none written before they are needed.
- **Surface.** File = module, private by default, `pub` to export;
  qualified imports and calls only (`Equal.equal(a, b)`, never `a.equal(b)`); one
  trait method rather than per-type names; explicit allocators and
  capability tokens; no value `if`/`match`.
- **Shipping.** Each feature lands with a benchmark program under the
  instruction-count gate and differential tests on all four backends
  (interpreter, C, Clang Wasm, Direct Wasm), and costs nothing when unused:
  a program that does not use it emits byte-identical artifacts.
- **No compatibility before 1.0.** Old forms are deleted, not deprecated.
- **Readability rule (owner, binding).** Words over sigils: a newcomer or
  agent reading a line aloud must be able to say what it does. Each new
  form below was picked from candidates by that read-aloud test.

## 1. Field-wise impls (`derive`) for static traits

**Problem.** Map keys, sort keys and log lines need equality, hashing,
ordering and a printable form; hand-written impls drift when a field is
added. SPEC.md lists `= derive` as not provided.

**Proposal.** A closed list of derivable traits, written on the impl:

| Spelling | Read aloud: what a newcomer thinks |
|---|---|
| `impl Equal for Point = derive` | "Equal equals derive?" jargon, looks like assignment |
| `derive Equal for Point` | "derive" is a Rust term; a second way to start an impl |
| **`impl Equal for Point from fields`** | "implement Equal for Point from its fields": says how |

Chosen: `impl Equal for Point from fields`, one impl per line: still an
`impl` (same grep, coherence rules); `from` is contextual, not a keyword.

**Trait names in full words (owner: "What is Eq?").** `Eq` becomes
`Equal` (`Equal.equal(a, b)`), `Ord` becomes `Ordered` (`Ordered.less(a, b)`,
today `Ord` in core/sort.crk), `Hash` stays (already a word; `Hashable`
read no better), `Debug` becomes `Describe`. `Iter`/`IterMut`
(base/iter.crk) follow the same rule; candidate `Iterate`/`IterateMut`,
read-tested before the rename. No compatibility before 1.0: old names deleted.

- **Derivable set (closed), all in declaration order:** `Equal`, `Hash`
  (hasher of docs/design/keyed-hash.md), `Ordered` (lexicographic; requires
  `Equal`, E229), `Describe` (docs/design/text-format-design.md 4.3).
  `Display` is **not** derivable: it is stable output a person writes. Enums derive by tag first, then payload.
- **Not a macro.** The compiler builds the body as ordinary IR from the
  field list; nothing user-written runs at compile time. It is checked like
  a written impl (E223 names the field lacking the trait). Compiled module
  interfaces record "derived" plus the field list hash.
- **Coherence unchanged.** It is an impl, so E226/E227 apply.
- **One equality rule.** `==` on a record or enum compiles only when the
  type implements `Equal` (written or `from fields`), and `a == b` always
  means `Equal.equal(a, b)`; `!=` is its negation. The built-in structural
  `==` on records is deleted (no compatibility before 1.0): each record
  compared today gains one `impl Equal for T from fields` line, and a
  missing impl is a compile error naming the type. Scalars, slices of
  scalars and text keep their built-in `==`. This gives `from fields` its
  first users (map keys, sorting, every existing record comparison).
- **Placement.** `Equal`, `Hash`, `Ordered` (from `core:sort`) in `base:`;
  `Describe` in `core:format`.

**Cost.** Zero when unused. A derived `Equal` emits the same instructions
as a hand-written one and today's structural `==`; benchmark: a map keyed
by a three-field record against its hand-written twin, equal counts.

**Why not comptime reflection.** A `fields(T)` loop (Zig's way) is the
"types computed by running code" path the direction refuses; a closed list
gives better errors and can open later without breaking anything.

**Open questions for the owner.**
1. Closed list `Equal, Hash, Ordered, Describe`? *Recommended: yes; `Default`
   added only when a program needs it.*
2. `Describe` or keep `Debug`? Readers named neither's purpose (read test).
   *Recommended: `Describe`, the word for what it does.*
3. Field order fixed to declaration order, no per-field skip attribute?
   *Recommended: yes; a field that must be skipped means a hand-written impl.*

### Read test (2026-12-17)

One fresh Haiku and one Sonnet reader per snippet, no Crank context, asked
"what does it do?"; intended meanings written first. Correct readings:

| Item | Candidates (correct) |
|---|---|
| derive | `from fields` 4/4, `= derive` 2/2, `derive Eq for` 2/2 |
| view type | `ref dyn W` 2/2, `ref any W` 0/2 (2 partly), `ref impl W` 0/2 (read as static) |
| view creation | `dyn(W, ref f)` 2/2, `any(W, ref f)` 2/2, `impl(W, ref f)` 1/2 |
| C keeps pointer | `keeps cb` 2/2, `retained CFn` 2/2 |
| trait names | `Eq`/`Equal`/`Equality`, `Ord`/`Order`, `Hash`/`Hashable` all 2/2; `Debug`/`Describe` 0/2 |

No reader took `any` as an untyped top type, but in a type it was read as
"any type implementing Writer" without the run-time choice. **The evidence
favours `dyn` over `any`, so section 2 keeps G3's `dyn`.** Derive and
`keeps` tie, so the choices stand. Names tie for these Rust-trained
readers; full words follow the owner's newcomer test, not this evidence.
Readers are models that know Rust, so this measures agents, not people.

## 2. `dyn`: runtime trait views (G3)

**State.** Built since: SPEC.md "Borrowed trait parameters". When this was written,
none of it was. generics-design G3 already fixes the cost of a runtime trait
view: two words, one lean read-only vtable per (trait, type) pair actually
coerced, one load plus one indirect call per call, no downcast, owning form
deferred.

**Spelling (G3's `dyn` kept; read test above).**

| Type / creation | Read aloud: what a newcomer thinks |
|---|---|
| **`ref dyn Writer`, `dyn(Writer, ref f)`** | "dynamic Writer": both readers named run-time dispatch |
| `ref impl Writer` | "some fixed impl": wrong, reads as static |
| `ref any Writer`, `any(Writer, ref f)` | "any type implementing Writer": run time not seen |

Chosen: `ref dyn Writer` / `mut dyn Writer`, made only by
`dyn(Writer, ref f)` (`mut f` for the writable view), owning form
`try dyn_in(Writer, mut alloc, move v)`. Calls stay qualified:
`Writer.write(out, bytes)` for either a `ref File` or a `ref dyn Writer`.

**Is it needed?** Ways to call code chosen at run time:

| Form | Data address | Per call | Per value | When it fits |
|---|---|---|---|---|
| `fn` value | none | indirect call | 1 word | stateless strategy |
| record of `fn` fields + state (G3.7) | typed, known | indirect call | 1 word per method + state | one state type, few methods |
| `ref dyn Trait` | erased | load + indirect call | 2 words; table shared | many types behind one trait |
| generic `T: Trait` | typed | direct, inlinable | none | type known at the call site |

A record of closures cannot hold "any type implementing `Writer`" without
an erased data address, which safe code cannot form (G3.7). Needed for
heterogeneous lists (plugins, configured sinks, compiler passes) and code size.

**Recommendation.** Build `ref dyn` / `mut dyn` with G3's costs, as one
slice, but only after a first real user exists in `core:` (candidate:
`core:format` `Writer` sinks, or `core:io` streams), and keep owning
`dyn_in` deferred. Generics stay the default; `dyn` must be written in a
type to exist. Benchmark: 1M calls through `ref dyn` against the same loop
with a `fn` field, counts gated; a program without `dyn` byte-identical.

**Open questions.**
1. Gate `dyn` on a first `core:` user rather than build it now?
   *Recommended: yes; the user decides the first object-safe trait.*
2. Upcast `ref dyn Sub` to `ref dyn Super`? *Recommended: not in slice 1
   (generics-design open question 4).*

## 3. Aliasing and provenance rules for `unsafe`

**Proposed author contract.** The rules below refine
[the unsafe allocation model](unsafe-model-design.md) for the operations in
SPEC. They require no new runtime metadata. The
[C wrapper checklist](../reference/c-interop.md#pointer-and-callback-lifetimes)
applies the rules at a foreign call.

- **P1. Origin and extent.** A pointer designates a position in one live
  allocation. The addressed place, array or slice determines the accessible
  range within it. A foreign result needs an equivalent guarantee from its
  producer. A copy, cast or offset preserves the origin and cannot enlarge the
  range or grant write access. Compute offsets in elements of the current
  pointee. Each intermediate position must be within the range or one past
  its end, without address wrap. One past permits stepping back, never a load
  or store. Adjacent allocations do not join. Neither headers nor unused
  capacity belong to a view of the initialized elements.
- **P2. Access.** Raw pointers may alias. An access must respect every active
  checked loan, including during callbacks. Use an exclusive loan only
  through that loan or a pointer derived from it. Never write through a
  read-only pointer or change storage under an ordinary shared loan.
  SPEC separately allows byte copies with `c.read` and `c.write` beside a
  `c.slice_from` view of writable storage. Indexing the view is typed.
  Do not mutate its bytes through a differently typed slice while it lives.
  These operations supply no synchronization.
- **P3. Representation.** A typed access needs the entire object in range.
  Meet the target alignment for aligned operations and typed views. For C
  pointer conversions also respect C's alignment requirements. A byte copy
  does not establish a new allocation or validate the representation. Read
  only initialized values, including valid live pointer fields where used.
  Do not interpret struct padding as initialized data. Apply SPEC's C bool
  normalization rule to C loads. A writable output region must be initialized
  before any reader receives it.
- **P4. Lifetime.** The author must keep the backing alive and stationary
  through the last access. End use before scope exit of local storage,
  replacement, relocation, release or reset. End affected element accesses
  before removal. Reacquire from the new place after a move. A recycled
  address or provider token does not revive an old pointer. Neither a pointer
  copy nor a callback registration extends a loan or transfers ownership.
  Slice arguments expire on return. A retained raw pointer needs a separate
  registration lifetime and cleanup protocol.
- **P5. Authority.** Numeric address equality proves neither origin nor
  liveness. `ptr.from_address` is for explicitly mapped device memory in a
  freestanding target. It cannot reconstruct a guest allocation. Foreign
  code and native providers must honor the original storage authority and
  release protocol. No alias may reach runtime metadata or free guest storage.

**Backend assumptions and checks.** P2 justifies C `restrict` on scalar
`mut` parameters and Direct Wasm caching of those scalars. No such inference
follows from distinct raw pointer values. The interpreter can diagnose some
invalid accesses. Native code and Wasm need not reproduce those diagnostics.
A successful unsafe compilation proves neither extent nor lifetime.

[The window model](../../tests/pass/ptr-window-model.crk) walks backward
from one past each subrange and compares the entire array with checked
indexing on all four backends. It uses `base:ptr`. Operations in `base:c`
are native only (E212 elsewhere). The [native cleanup
fixture](../../tests/native-c-interop/cleanup.crk) exercises a retained
raw pointer and callback during a later import and unregisters on both
ordinary return and propagated failure. The [cast](../../tests/reject/c-cast-read-only-view.crk)
and [view escape](../../tests/reject/c-offset-view-escape.crk) fixtures
pin the static checks. A checked shadow loan map and syntax for declaring
retention remain open design questions.

## 4. Parallel tasks on Wasm

**State.** Built since, as a separate runner: [Wasm workers](../reference/wasm-workers.md).
An ordinary Wasm build still runs tasks in order. On 2026-12-17:
`--threads` was native only; every Wasm build ran tasks
sequentially and `thread.pool` failed with an ordinary error there
(shared-atomics-design status line; concurrency-design 5.2 "Wasm without
threads"). The Clang Wasm design for threads exists (shared memory,
per-thread shadow stack, allocator lock, host "start worker" import in the
wasi-threads shape); Direct Wasm needs atomic opcodes and a locked free list.

**Outside status (to verify before building).** Wasm threads (shared
memory, atomics) ship in browsers behind cross-origin isolation and in
Wasmtime; wasi-threads is legacy, to be replaced by component-model
shared-everything threads, not yet stable, so its host contract may change.

**Recommendation.** Keep Wasm sequential for now. Programs stay portable
because parallelism is chosen explicitly (`task.parallel(host)` needs the
`threads` capability, `task.sequential()` always works), so the same
source runs on Wasm with the same results. Revisit when one of these holds:
a Wasm benchmark target needs parallel speedup, or WASI ships a stable
threads design. Then build Clang Wasm first (smaller), Direct Wasm last,
each with differential tests against native `--threads` results.

**Open questions.**
1. Keep Wasm sequential until WASI threading is stable? *Recommended: yes.*
2. If a browser user appears first, accept a browser-only Worker host
   import ahead of WASI? *Recommended: only behind a host capability, as
   concurrency-design D4-5 already allows.*

## Order

Steps 1 to 3 are built. For step 4 see the state in section 4.

1. Full-word trait names, then `from fields` impls (Equal, Hash, Ordered, Describe)
   with the one `==` rule: needed by `core:` maps and sorting.
2. Unsafe contract P1-P5 into SPEC.md: text and fixtures, no codegen change.
3. `ref dyn`, once a `core:` user is chosen.
4. Wasm threads: parked behind the conditions of section 4.
