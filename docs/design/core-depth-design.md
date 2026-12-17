# Core depth: derive, dyn, unsafe aliasing and Wasm threads (design)

Status: proposal, 2026-12-17, design only. Phase B (depth of the language
core, which `base:`, `core:` and `vendor:` all build on).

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
  qualified imports and calls only (`Eq.eq(a, b)`, never `a.eq(b)`); one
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

**Problem.** Records used as map keys, sort keys or log lines need `Eq`,
`Hash`, `Ord` and a printable form. Writing each impl by hand is
mechanical, easy to get wrong when a field is added, and the field-order
choice is invisible in review. SPEC.md lists `= derive` as not provided.

**Proposal.** A closed, compiler-known list of derivable traits, written on
the impl, not on the type (no attributes exist):

| Spelling | Read aloud: what a newcomer thinks |
|---|---|
| `impl Eq for Point = derive` | "Eq equals derive?" jargon, looks like assignment |
| `derive Eq for Point` | "derive" is a Rust term; a second way to start an impl |
| **`impl Eq for Point from fields`** | "implement Eq for Point from its fields": says how |

Chosen: `impl Eq for Point from fields`, one impl per line. It stays an
`impl` (same grep, same coherence rules) and `from fields` names the rule
the body follows. `from` is contextual after an impl head, not a keyword.

- **Derivable set (closed):** `Eq` (field-wise, declaration order),
  `Hash` (feeds each field in declaration order to the hasher of
  docs/design/keyed-hash.md), `Ord` (lexicographic in declaration order;
  requires `Eq`, E229 as today), `Debug` (from
  docs/design/text-format-design.md 4.3; field names and values, no
  allocation). `Display` is **not** derivable: it is stable program output
  and must be written by a person. Enums derive by tag first, then payload.
- **Not a macro.** The compiler synthesises the impl body as ordinary IR
  from the type's field list; nothing user-written runs at compile time and
  no syntax is generated. The derived impl is checked like a written one
  (each field's type must implement the trait, E223 naming the field), so
  errors appear at the impl line. Compiled module interfaces record "derived"
  plus the field list hash, so an interface change is visible.
- **Coherence unchanged.** `from fields` is an impl, so E226/E227 apply: only
  the type's module or the trait's module may write it.
- **Interaction with built-in `==`.** Today `==` on records is structural
  and built in. Recommendation: keep `==` as the built-in for types without
  an `Eq` impl, and make `==` call `Eq.eq` when one exists, so a derived
  impl and `==` are the same function (one rule, no second equality).
- **Placement.** `Eq`, `Hash` and `Ord` (moved from `core:sort`) in
  `base:`, as they need no OS; `Debug` in `core:format`.

**Cost.** Zero when unused: no derive, no code. A derived `Eq` must emit
the same instructions as the hand-written one; the benchmark is a map keyed
by a three-field record, gated against its hand-written twin (equal counts
on all backends).

**Why not comptime reflection instead.** A comptime `fields(T)` loop would
let users write their own derives (Zig's way), which is the "types computed
by running code" path the direction refuses. A closed list is smaller,
gives better errors and keeps interfaces simple. It can open later without
breaking anything written against the closed list.

**Open questions for the owner.**
1. Closed list `Eq, Hash, Ord, Debug`? *Recommended: yes; `Default` added
   only when a program needs it.*
2. `==` dispatches to `Eq.eq` when an impl exists? *Recommended: yes.*
3. Field order fixed to declaration order, no per-field skip attribute?
   *Recommended: yes; a field that must be skipped means a hand-written impl.*

## 2. `any`: runtime trait views (`dyn` in G3)

**State.** generics-design G3 already fixes the cost of a runtime trait
view: two words, one lean read-only vtable per (trait, type) pair actually
coerced, one load plus one indirect call per call, no downcast, owning form
deferred. None of it is built.

**Spelling (amends G3's `dyn`; Readability rule).**

| Type / creation | Read aloud: what a newcomer thinks |
|---|---|
| `ref dyn Writer`, `dyn(Writer, ref f)` | "dyn"? dynamite, dynamic what? needs Rust |
| `ref impl Writer` | "some fixed impl": wrong, reads as static |
| **`ref any Writer`, `any(Writer, ref f)`** | "a reference to any Writer": chosen at run time |

Chosen: `ref any Writer` / `mut any Writer`, made only by
`any(Writer, ref f)` (`mut f` for the writable view), owning form
`try any_in(Writer, mut alloc, move v)`. `any` reads as Swift's
existential and is not yet a word in Crank. Calls stay qualified:
`Writer.write(out, bytes)` for either a `ref File` or a `ref any Writer`.

**Is it needed?** Compare the three ways to call "some code chosen at run
time":

| Form | Data address | Per call | Per value | When it fits |
|---|---|---|---|---|
| `fn` value | none | indirect call | 1 word | stateless strategy |
| record of `fn` fields + state (G3.7) | typed, known | indirect call | 1 word per method + state | one state type, few methods |
| `ref any Trait` | erased | load + indirect call | 2 words; table shared | many types behind one trait |
| generic `T: Trait` | typed | direct, inlinable | none | type known at the call site |

The record-of-closures form cannot hold "any type implementing `Writer`"
without an erased data address, which safe code cannot form (G3.7). The
cases that need that are heterogeneous lists (plugins, a `Writer` chosen
from configuration, compiler passes in a self-hosted Crank), and code-size
limits where specialising every caller is too much.

**Recommendation.** Build `ref any` / `mut any` with G3's costs, as one
slice, but only after a first real user exists in `core:` (candidate:
`core:format` `Writer` sinks, or `core:io` streams), and keep owning
`any_in` deferred. Generics stay the default; `any` must be written in a
type to exist. Benchmark: 1M calls through `ref any` against the same loop
with a `fn` field, counts gated; a program without `any` byte-identical.

**Open questions.**
1. Gate `any` on a first `core:` user rather than build it now?
   *Recommended: yes; the user decides the first object-safe trait.*
2. Upcast `ref any Sub` to `ref any Super`? *Recommended: not in slice 1
   (generics-design open question 4).*

## 3. Aliasing and provenance rules for `unsafe`

**State.** unsafe-model-design already defines provenance per allocation
(U4), metadata outside any provenance (U9), no type-based aliasing, and the
author obligations A1-A4. The C backend emits `restrict` only on scalar
`mut` parameters (crank_lang/backends/c/backend.py, "Scalars only");
slices and records get none (ideas-review-2026-12.md E3; `restrict` on
slices decided "later", 2026-12-14).

**Pointer rules (proposed, stated once in SPEC.md).** Written as plain
duties, using SPEC's shipped spellings (`c.pointer_of`, `c.read`,
`c.write`), no new syntax:

- P1. Two pointers may point at the same memory. Nothing assumes they do not.
- P2. Code inside `unsafe` must not touch memory that is lent `mut` to
  someone else (A1), and must not write memory lent read-only (A2). This
  is the only promise the optimizer takes from `unsafe` code.
- P3. `c.pointer_of(mut s)` borrows `s` writably for as long as the
  pointer is used (A3); `c.pointer_of(s)` is never written through.
- P4. C does not keep a pointer after the call returns, unless the
  `vendor:` wrapper says it keeps it and keeps the memory alive (A4).
- P5. A number becomes a pointer only through `mmio.region` in `base:`;
  there is no general cast, so where a pointer came from is never guessed.

**What the C backend's `restrict` relies on.** Exactly P2 for scalar
`mut` parameters: during the call, the pointee is reached only through
that parameter. Safe code guarantees it via E112/E172; unsafe code must not
break it through a raw pointer to the same scalar. Direct Wasm's local
caching of `mut` scalars relies on the same rule, so the four backends
agree on what a violating program may observe: it is undefined, and the
interpreter is the oracle only for programs that keep P1-P5.

**Recommendation.** Fold P1-P5 into SPEC.md's unsafe section as the single
contract, with one rejection fixture per checkable part (E371 and the
existing E112/E172 cases) and a differential fixture that writes through a
raw pointer outside any loan and agrees on all four backends. Keep
`restrict` on slices off until a benchmark loses to C for that reason.
No user-written `noalias`.

**Open questions.**
1. Make the interpreter detect P2 violations in a checked mode (shadow
   loan map), not by default? *Recommended: yes, later, as a test aid.*
2. Let a `vendor:` extern declare that C keeps a pointer, rather than say
   it in prose? Candidates: `#[retains(cb)]` (an attribute; Crank has
   none), `cb: retained CFn(...)` (reads as a type), **`... keeps cb`**
   after the signature ("C keeps cb"). *Recommended: `keeps cb`, when the
   first `vendor:` binding needs it.*

## 4. Parallel tasks on Wasm

**State.** `--threads` is native only; every Wasm build runs tasks
sequentially and `thread.pool` fails with an ordinary error there
(shared-atomics-design status line; concurrency-design 5.2 "Wasm without
threads"). The Clang Wasm design for threads exists (shared memory,
per-thread shadow stack, allocator lock, host "start worker" import in the
wasi-threads shape); Direct Wasm needs atomic opcodes and a locked free list.

**Outside status (to verify before building).** The Wasm threads proposal
(shared memory, atomics) is shipped in browsers behind cross-origin
isolation and in Wasmtime; wasi-threads is a legacy proposal that the WASI
group has said will be replaced by a component-model threading design
(shared-everything threads), not yet stable. Building on wasi-threads now
risks a host contract that changes.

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

1. `from fields` impls (Eq, Hash, Ord, Debug): needed by `core:` maps and sorting.
2. Unsafe contract P1-P5 into SPEC.md: text and fixtures, no codegen change.
3. `ref any`, once a `core:` user is chosen.
4. Wasm threads: parked behind the conditions of section 4.
