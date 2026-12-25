# Handles, boxes and stored views: design

Status: partly built.

- Built: `Slab(T)` and `Id(T)` with the brand rules, the removed bounds check and the niche enum
  layout (slices 1 to 3 and 7; #81, SPEC.md "Slabs and ids"), [records that hold
  views](../reference/stored-views.md) (part of slice 6), and [`core:box`](../reference/box.md)
  (#276, SPEC.md "Owning boxes"), a library type over one buffer slot.
- Not built: a type that contains itself through a box (E121 today; use `Id`), the typed 8-byte
  `Handle(T)` of slice 5 (`core:pool` keeps its untyped handle with a pool id), `arena_put` and
  `arena_box`, and sibling brands (slice 8).

Written 2026-12-10. It answers two needs of that day: binary-trees needed "checked handles or arena
pointers", and stored views were refused (E120).

Sources read: ROADMAP.md, the [project principles](https://github.com/CristianNichifor/crank-lang/blob/344aa097bcbb68c98ec797359dd0f2f747e9d091/docs/PRINCIPLES.md),
SPEC.md, core/pool.crk, the pages on [pools](../reference/pool.md), [arenas](../reference/arenas.md),
[allocation domains](allocation-domains-design.md) and [borrowed results](borrowed-results-design.md),
and binary-trees `main.{uni,c}`.

**Dependency:** D6, self-hosting the compiler (ROADMAP phase 6), consumes
this design for its AST and type graph; see section 5.

## Where the compiler stands today

- **Recursive values are rejected.** `Checker.check` (crank_lang/frontend/frontend.py:1155)
  raises E121 "Recursive value type has infinite size". `_storable`
  (crank_lang/frontend/frontend.py:966) also refuses recursive nominal types as `Buffer` elements.
- **Views cannot be stored.** `valid_type` (crank_lang/frontend/frontend.py:877) and
  crank_lang/frontend/generic_data.py:74 raise E120 for a `[]T` field in a record, array, enum or
  error union.
- **Origins are inferred for views only.** `analyze_origins` (crank_lang/semantics/origins.py:502)
  infers the set of parameters that can back a returned `[]T` or `ref T`, and
  rejects mutation or transfer of a backing root while the view lives (E171,
  E172). crank_lang/semantics/arena_provenance.py (`analyze_arena_provenance`, line 893) carries
  owner-to-arena dependencies. There are no lifetime annotations.
- **Indexing is always checked** unless a proof exists. Native C wraps the
  index in `uni_index(idx, len)` (crank_lang/backends/c/backend.py:260, 266). Direct Wasm drops the
  check only through `proven_index` and `proven_array_index`
  (crank_lang/backends/direct_wasm/direct_wasm_memory.py:1780, 1837), used by `place` (line 831).
- **`core.pool` handles are fully dynamic.** `Handle` is 24 bytes and
  untyped; `valid` compares pool id, slot bound, occupied flag and generation.
- **binary-trees** is an index arena in both languages: `Buffer(Node)` with
  `usize` children in Crank, `struct node { size_t left, right; }` in C. The
  layouts match; Crank pays `uni_index` on `nodes[index]` in `check` and on
  the two child stores in `build`. The ~340M-instruction gap attributed to
  those checks was not re-measured here; slice 3 must measure it.

## Design in one page

Four independent additions, none used by existing programs.

| Feature | Use | Runtime check on access |
| --- | --- | --- |
| `Slab(T)` and `Id(T)` | append-only node stores: trees, graphs, ASTs, IR | none (static proof) |
| `Pool(T)` and `Handle(T)` | stores with removal and slot reuse | generation compare (kept) |
| `Box(T)` | owning indirection for recursive value types | none (unique owner) |
| view-carrying records | `[]T` and `ref T` fields, including arena references | none (static origins) |

Locked constraints (owner-reviewed): safe code never holds a raw address;
every link is checked by slab, pool or arena provenance; there is no runtime
reference counting anywhere; generation checks are allowed and are removed
only by a recorded proof.

## 1. `Slab(T)` and `Id(T)`: handles proven valid

`Slab(T)` is an owning, append-only sequence. `Id(T)` is a copyable 32-bit
index into one slab. Both are compiler-known generic types, like `Buffer(T)`.

```text
slab_reserve(T, mut allocator, capacity: usize) -> mem.Error!Slab(T)     // any allocator, arenas too
slab_push(mut slab, value: T) -> mem.SlabError!Id(T)     // fails with SlabFull
slab[id]                                         // place: read, write, field access
slab.len                                         // usize
slab_clear(mut slab)                             // standalone; see rule H4
id_index(id) -> usize                            // for printing and hashing

```

There is no pop, remove, truncate or swap-remove, and no way to build an `Id`
from an integer. `Id(T)` has no null value; absence is an enum, as elsewhere
in Crank.

### binary-trees with handles

```text
enum Child { None, Some(Id(Node)) }
type Node { left: Child, right: Child }

fn build(nodes: mut Slab(Node), depth: i32) -> mem.SlabError!Id(Node) {
    let id = try slab_push(mut nodes, Node {left: Child.None, right: Child.None})
    if depth > 0 {
        let left = try build(mut nodes, depth - 1)
        let right = try build(mut nodes, depth - 1)
        nodes[id].left = Child.Some(left)      // no bounds check
        nodes[id].right = Child.Some(right)    // no bounds check
    }
    return id
}

fn check(nodes: ref Slab(Node), id: Id(Node)) -> i64 {
    match nodes[id].left {                     // no bounds check
        Child.None { return 1 }
        Child.Some(left) {
            match nodes[id].right {
                Child.None { return 1 }
                Child.Some(right) { return 1 + check(nodes, left) + check(nodes, right) }
            }
        }
    }
}
```

`tree_check` and `run` change only `buffer.reserve` to `slab_reserve`. `Node`
mentions itself only through the fixed-size `Id(Node)`, so E121 does not apply.

### Checking rules

Every `Id` value has a static **brand**: the one slab binding it indexes.
Brands reuse the origin machinery in crank_lang/semantics/origins.py, with one difference from
views: a brand does not lend the slab's storage, so pushing to the slab while
ids are live is allowed.

- **H1 (mint).** `slab_push(mut s, v)` returns an id branded `s`.
- **H2 (use).** `s[id]` requires the brand of `id` to be exactly `s`. An id
  whose brand is a set of two or more slabs (a branch merge) is rejected. E240.
- **H3 (closure).** A value stored into an element of `s`, by `slab_push` or
  by assignment through `s[id]`, may contain only ids branded `s`. An id read
  out of `s[id]` is branded `s`. A record or enum local that contains ids
  carries the union of their brands. E241.
- **H4 (no shrink).** `slab_clear`, moving the slab and destroying it end the
  brand. Any later use of an id with that brand is rejected, in the same pass
  that checks `arena_reset` against live views. E242.
- **H5 (containment).** Ids may live in locals, parameters, returns, and
  elements of their own slab. They may not be stored in other containers,
  error payloads, exported globals or foreign calls in the first slices. E243.
- **H6 (signatures).** Function summaries record which slab parameter brands
  each id parameter and result, inferred across recursion as view origins are
  today. `check` above gets "`id` is branded `nodes`"; `build` gets "result
  is branded `nodes`". Calls substitute the actual bindings. Exported
  functions must spell the brand, `id: Id(Node) in nodes`, and the checker
  compares it with the inferred one. E244.

- **H7 (handles and fields).** H2 to H5 apply to `Id` only. A `Handle(T)`
  (section 2) has no brand: every access through it is generation-checked,
  so it is an ordinary copyable value and may be stored wherever one may,
  including record fields, enum payloads, `Buffer` elements, and elements
  of any `Slab` or `Pool`, the pool it indexes included. A pool element
  may not contain an `Id` (H5). A slab held in a record field is branded by
  its place path (`c.ast`); moving or destroying the record ends the brand
  (H4). Like ids, handles do not cross foreign calls or C exports.

H2 and H5 are conservative on purpose. Long-lived or side-table links use
`Pool` (section 2) until slice 8 binds an id field to a sibling slab field.

### The validity proof (to be copied into SPEC.md)

Claim: at every `s[id]` accepted by H2, `id.index < s.len`.

1. Ids are created only by `slab_push` (H1, no constructor, no cast). At
   creation `id.index = s.len - 1 < s.len`.
2. `s.len` never decreases while any id branded `s` can be used: the only
   operations that lower it are clear, move and destroy, and H4 rejects later
   uses. Growth reallocates but keeps indices.
3. An id reaches a use either through locals, parameters and returns, where
   the brand is tracked exactly (H6), or out of an element of `s`, where H3
   guarantees it was branded `s` when stored.
4. Therefore the id at any accepted use was minted by this `s`, and by 1 and 2
   its index is below the current length.

The bound check is removed on that proof alone. No solver or path-sensitive
reasoning is involved, which matches the stance in SPEC "Static rules".

### Lowering

`Slab(T)` uses the `Buffer(T)` descriptor and allocator paths unchanged
(crank_lang/backends/shared/backend_layouts.py, crank_lang/backends/shared/backend_sequence.py, crank_lang/backends/direct_wasm/wasm_allocator.py). `Id(T)` is a
`u32`. `slab_push` is `buffer.push` plus a length test against 2^32 - 1.

| Backend | `s[id]` |
| --- | --- |
| Interpreter (crank_lang/interpreter/runtime.py) | list index; an out-of-range id raises an internal compiler error, not a language trap |
| Native C (crank_lang/backends/c/backend.py:260-266) | `data[id]` without `uni_index`; the IR node carries `proof="slab-brand"` |
| Clang Wasm | same emitted C |
| Direct Wasm (crank_lang/backends/direct_wasm/direct_wasm_memory.py `place`) | treated as `proven_index`: `base + id * stride` with no compare |

crank_lang/ir/ir_verify.py gains one rule: an unchecked index must name its proof, and the
only proofs are the existing fixed-array and range proofs and `slab-brand`.

### Why the binary-trees gap closes

Per node today: one checked load in `check` and, for inner nodes, two checked
stores in `build`, each a length load, compare and trap branch. With ids all
three disappear and the access is the address computation C emits. What
still differs from C:

- `slab_push` still tests capacity and returns `mem.SlabError!Id`; the C port writes into a
  preallocated block with no test. This is one compare per node.
- `Child` is a tagged enum. With today's enum layout `Node` is 16 bytes, the
  same as C. Slice 7 adds a niche for `enum { None, Some(Id(T)) }` (index
  2^32 - 1 is never minted), which makes `Node` 8 bytes, half of the C
  port's, and turns the `match` into one compare.

## 2. `Pool(T)` and `Handle(T)`: checked handles

When entries are removed, no static proof exists, so the check stays and is
made cheaper and typed. This is a library change to core/pool.crk.

- `Handle` becomes `Handle(T)`: a handle to a `Pool(Text)` cannot be passed
  to a `Pool(Node)`. Wrong-type use is a compile error instead of a
  run-time "invalid handle".
- Layout shrinks from 24 bytes to 8: `{slot: u32, generation: u32}`; a slot
  still retires at the maximum generation. `pool_id` moves to a debug-profile
  assertion: in release a foreign handle of the same `T` fails the generation
  compare or reads a live `T` from the wrong pool, a logic error and not
  undefined behaviour. The owner may keep `pool_id` (16 bytes) instead.
- `get_ref` keeps returning `E!ref T`. A new `get(pool, handle) -> T` for
  copyable `T` traps on a stale handle, matching checked indexing.

## 3. `Box(T)`: owning indirection

```text
enum Expr { Num(i64), Add(Pair), Neg(Box(Expr)) }
type Pair { left: Box(Expr), right: Box(Expr) }
```

- `box(value: T) -> mem.Error!Box(T)` allocates in the default domain and
  `arena_box(mut arena, value)` in an arena, under the `buffer.reserve`
  provenance rules. `unbox(move b) -> T` moves out and frees.
- A `Box(T)` is never null, has one owner, and is move-only. It converts to
  `ref T` or `mut T` where a parameter expects one, and field access goes
  through it. crank_lang/semantics/ownership.py `owns` treats it like `Buffer(T)`.
- E121 changes: a type cycle is accepted when every cycle passes through
  `Box`, `Slab`, `Id`, `Buffer` or `Pool`. `_storable`
  (crank_lang/frontend/frontend.py:966) accepts the same cycles.
- **Destruction is iterative.** A recursive destructor would overflow the
  stack at a depth that differs per backend, which breaks principle 3. The
  generated destructor for a self-recursive type keeps a worklist threaded
  through the boxes being freed, so it needs no allocation and no recursion.
- Lowering: one pointer to a `T`-sized allocation on native and both Wasm
  backends, a one-slot cell in the interpreter; crank_lang/semantics/liveness.py
  `insert_last_use_drops` schedules the drop like any owner. A box costs one
  allocation per node, so large trees should prefer a slab.

## 4. View-carrying records and arena references

E120 is narrowed. A record may have `[]T` and `ref T` fields; such a record
is **view-carrying** and is treated as a view itself:

- Its origin is the union of the origins of its view fields.
  `analyze_origins` already unions origins across branches; the record is
  one more carrier.
- It may be a local (`let` only, like E170 for views), a parameter, or a
  result with an inferred origin. Field assignment after construction is
  rejected. E245.
- Not yet an enum or error payload, array element or container element:
  E120 keeps firing there, and crank_lang/frontend/generic_data.py:74 until slice 6.
- Mutation or transfer of any backing root is rejected while the record
  lives, by the existing E171 and E172 checks.

**Arena references** fall out of this. `arena_put(mut arena, value: T) -> mem.Error!ref T`
bump-allocates one immutable `T` and returns a reference whose origin is the
arena. The region lifetime is the arena binding: `arena_reset` and arena
destruction are already rejected while a dependent view is live (SPEC
"Allocation domains"). A type may link through `ref` to itself, for example
`type Pair { left: ref Tree, right: ref Tree }` inside `enum Tree`, built
bottom-up with `try arena_put(mut a, Tree.Fork(Pair {left: l, right: r}))`.

A value put into arena `a` may contain only references whose origin is `a`
(the closure rule H3 again; E241). The data is immutable and built bottom-up,
so there are no cycles and no aliasing questions. Mutable linked data uses a
slab. Lowering is a plain address on native and Wasm (crank_lang/backends/direct_wasm/wasm_arena.py,
runtime/c/c_arena_runtime.h bump path) and a cell reference in the interpreter.

## 5. Sufficiency for the self-hosted compiler (D6)

Boxes and handles must represent the compiler AST and type graph with no
raw pointers. One slab per tree, typed handles between stores:

```text
enum Link { None, Some(Id(Ast)) }
type Ast {
    kind: u8                  // tag from the lexer/parser tables
    token: u32                // index into the token buffer
    first_child: Link         // same-slab ids: unchecked by H3
    next_sibling: Link
    ty: Handle(Type)          // cross-store link: generation-checked
}

enum Type { Int(u8), Slice(Handle(Type)), Fn(Sig), Named(u32) }
type Sig { params: Buffer(Handle(Type)), result: Handle(Type) }

type Compiler { ast: Slab(Ast), types: Pool(Type) }
```

- Tree edges (`first_child`, `next_sibling`) stay inside one slab, so they
  are proven and cost nothing.
- Links into another store (`Ast.ty`, type-to-type edges) use `Handle(Type)`,
  stored in slab elements, pool elements and buffers under H7:
  8 bytes, one generation compare, no reference count. If the type table
  never removes entries it becomes a `Slab(Type)` and slice 8 proves the
  compare away with a declared brand on the field.
- Small fixed-shape recursion uses `Box`; interned names are `u32` indices
  (docs/internals/compiler-data-layout.md). Teardown is one slab drop: ids do not own,
  so there is no per-node free and no cycle to break.

## New diagnostics

| Code | Message |
| --- | --- |
| E240 | Id does not belong to this slab (brand is `a`, indexed `b`; or brand is ambiguous) |
| E241 | Stored value links outside its own slab or arena |
| E242 | Id used after its slab was cleared, moved or destroyed |
| E243 | Ids cannot be stored here; use `Pool` handles for long-lived links |
| E244 | Exported function must declare the slab of each Id (`in name`), or declared brand differs from the inferred one |
| E245 | View-carrying records are immutable after construction |
| E121 | (changed) accepted when every cycle passes through an indirection |
| E120 | (narrowed) views in enums, arrays, containers and error unions |

E240 to E249 is the handles range in the diagnostic registry of
docs/design/design-order.md (branch `docs/design-order`); the highest code in the
tree is E212.

## Interactions

- **Ownership.** `Slab`, `Box` and `Pool` are move-only owners. `Id` and
  `Handle` are copyable. Dropping a slab drops its elements in index order.
- **Borrowing.** `ref slab[id]` is a view of slab storage and does block
  `slab_push` while it lives (growth may move the storage); an `Id` does not.
  This is the reason to hold ids, not refs, across pushes.
- **Comptime generics.** The new types elaborate through crank_lang/frontend/generic_data.py like
  `Buffer(T)`. Brands are static facts, not type parameters: no extra
  specialisation, nothing in the call ABI.
- **Errors.** Every allocating operation returns `!`. A failed `slab_push`
  leaves length and existing ids unchanged (the transactional growth rule in
  docs/reference/arenas.md). `E!Id(T)` keeps its brand through `try` and `catch`.
- **Capabilities and domains.** No new capability; arena forms take
  `mut Arena` explicitly. crank_lang/semantics/function_effects.py and crank_lang/semantics/allocator_effects.py list
  the new builtins as allocating.
- **Foreign code and concurrency.** Ids, boxes and view-carrying records do
  not cross foreign calls or C exports. Threads are out of scope.

## Comparison

| Language | Linked data | Cost or risk | Crank difference |
| --- | --- | --- | --- |
| Rust | `Box<T>`, `&'a T` in structs, index arenas (`slotmap`, `typed-arena`) | index arenas keep the bound check; removing it needs `unsafe` or generative lifetimes (`indexing`, GhostCell); lifetime annotations spread through signatures | `Id` access is unchecked by a built-in proof; brands are inferred, written only on exports |
| Zig | pointers, `ArenaAllocator`, `MultiArrayList` with `enum(u32)` indices (the compiler's own style) | no temporal safety; a stale pointer or foreign index is undefined in ReleaseFast and unchecked for brand in ReleaseSafe | same data layout, with the brand and bounds proven |
| Go | pointers under a garbage collector | safe, but allocation per node, GC pauses and write barriers | no collector; slab or arena frees in one step |
| Swift | `indirect enum`, classes with ARC | reference counts on every copy; recursive deinit can overflow the stack | `Box` is unique, uncounted, and destroyed iteratively |
| C++ | `unique_ptr`, raw pointers, `string_view` members | dangling views and pointers are undefined behaviour | stored views are origin-checked |

## Principles check

1. **Safety by default.** Can safe code reach undefined behaviour? No. The
   only unchecked access is `slab[id]`, covered by the proof above; `Box` is
   unique and non-null; stored views and arena references use the existing
   origin checks. Conservatism is stated: H2 (no merged brands), H5 (ids only
   in their own slab), immutable view-carrying records, immutable arena
   references. The 8-byte `Handle` trades cross-pool detection for size and
   is flagged for an owner decision.
2. **Proven checks cost nothing.** Is there a proof, and is it in SPEC.md?
   The proof is "The validity proof" above; slice 2 copies it into SPEC.md
   before slice 3 removes any check. Pool checks have no proof and stay.
3. **One meaning on all four backends.** The lowering table covers the
   interpreter, native C, Clang Wasm and Direct Wasm. The removed check can
   never fire, so trap behaviour is unchanged. Iterative box destruction
   removes the one place backends would differ (stack depth). Differential
   fixtures are in the test plan.
4. **Performance at or beyond C, Rust, Go and Zig.** Baseline: C `-O3`
   binary-trees by executed instructions (`tools/bench/bench_changed.py`). Expected: the
   `uni_index` cost disappears; the named remainder is the capacity test in
   `slab_push`. These are predictions until slice 3 records counts.
5. **Explicit over implicit.** Allocation is visible: `slab_reserve`,
   `slab_push`, `box`, `arena_put` all return `!` and need `try`.
   Ownership moves with `move`. Brands are inferred inside a module, as view
   origins are, and written at exports (H6).
6. **Zero cost when unused.** New builtins and types only; no existing
   layout or `Buffer` indexing changes. Slice 1 is gated by identical counts
   on the five existing programs (`--max-count-increase 1`). Covering
   benchmarks are listed below.
7. **Established standards.** No new ABI: ids are `u32`, boxes are C
   pointers, Wasm stays within the core specification. Generational indices
   follow the common slot-map design; dropping `pool_id` is a recorded departure.
8. **Measure and record.** Each slice records before and after instruction
   counts in benchmarks/programs/RESULTS.md and the status table in
   ROADMAP.md. If slice 3 does not close the gap, that is recorded as a
   negative result with the measured cause.

## Benchmarks that gate it

- **binary-trees** (existing, `PROGRAM_WORKLOADS` in tools/bench/bench_changed.py:227):
  `main.crk` is rewritten as in section 1. Gate: executed instructions fall
  against `origin/dev`; the ratio to C is recorded.
- **expr-tree** (new): parse and evaluate a boxed `Expr`, with C, Rust, Go
  and Zig ports. Gates `Box` and iterative destruction.
- **pool-churn** (new): insert, look up and remove through `Handle(T)`.

## Test plan

- tests/pass: slab build and traverse, ids through recursion and `try`,
  boxed enum, 1M-deep box chain destroyed without stack growth, view-carrying
  record, arena tree followed by reset.
- tests/reject: one fixture per new diagnostic, plus a forged id, a box-free
  cycle (E121 still fires) and an arena reset with a live `ref`.
- tests/trap: a stale `Handle(T)` through `get` traps alike on all backends.
- Differential: add the pass fixtures to tests/test_wasm_differential.py and
  the generator in tools/checks/fuzz_differential.py (random tree shapes, compare check
  sums and trap outcomes on the four backends).
- Sanitizers: ASan and leak fixtures; `live_allocations()` returns to start.
- Unit: crank_lang/ir/ir_verify.py rejects an unchecked index without a named proof;
  tests/test_pool.py for typed handles; tests/test_handles.py for summaries.

## Implementation plan

Each slice is one pull request into `dev`, with its fixtures and counts.

| # | Slice | Main files | Rough size |
| --- | --- | --- | ---: |
| 1 | `Slab(T)`, `Id(T)` types and builtins, checked access everywhere (no proof yet) | crank_lang/frontend/frontend.py, crank_lang/frontend/generic_data.py, crank_lang/ir/ir.py, crank_lang/backends/shared/backend_sequence.py, crank_lang/backends/direct_wasm/direct_wasm_memory.py, crank_lang/interpreter/runtime.py | 600 lines |
| 2 | Brand analysis H1-H6, E240-E244, proof text in SPEC.md | crank_lang/semantics/origins.py, crank_lang/semantics/arena_provenance.py, SPEC.md, tests/reject | 500 lines |
| 3 | Remove the proven check on all four backends; rewrite binary-trees; record counts | crank_lang/backends/c/backend.py, crank_lang/backends/direct_wasm/direct_wasm_memory.py, crank_lang/ir/ir_verify.py, benchmarks | 250 lines |
| 4 | `Box(T)`, E121 relaxation, iterative destruction, expr-tree benchmark | crank_lang/frontend/frontend.py, crank_lang/semantics/ownership.py, crank_lang/backends/shared/backend_cleanup.py, crank_lang/backends/direct_wasm/direct_wasm.py, crank_lang/interpreter/runtime.py | 700 lines |
| 5 | Typed 8-byte `Handle(T)` in core/pool.crk, pool-churn benchmark | core/pool.crk, docs/reference/pool.md, tests/test_pool.py | 200 lines |
| 6 | View-carrying records, E245, narrowed E120, `arena_put` and `arena_box` | crank_lang/frontend/frontend.py, crank_lang/frontend/generic_data.py, crank_lang/semantics/origins.py, crank_lang/backends/direct_wasm/wasm_arena.py, runtime/c/c_arena_runtime.h | 700 lines |
| 7 | Niche layout for `enum { None, Some(Id(T)) }` | crank_lang/ir/enum_lowering.py, crank_lang/backends/shared/backend_layouts.py, crank_lang/backends/direct_wasm/direct_wasm.py | 300 lines |
| 8 | Sibling brands: `type Tree { nodes: Slab(Node), root: Id(Node) in nodes }` | crank_lang/semantics/origins.py, crank_lang/frontend/frontend.py | 400 lines |

Slices 1 to 3 are the binary-trees path; 4, 5 and 6 are independent.

## Decided (2026-12-10)

From [docs/design/design-order.md](design-order.md) section 5:

1. D2-1: drop `pool_id` in release handles (8 bytes) and assert it in the debug
   profile; a foreign handle is a logic error, not undefined behaviour. Confirm
   with `pool-churn` counts.
2. D2-2: infer brands inside a module; spell `in name` on exports.
3. D2-3: no infallible `slab_push` until D2.3 measures the remaining compare;
   if added, the capacity test is removed only by a recorded proof.
4. D2-4: rule H7 is accepted; a `Handle` is checked at every use, so it needs
   no containment rule.
