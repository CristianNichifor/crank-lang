# Sticky allocation failure with compiler-enforced verify: design

Status: design, approved for writing by the owner on 2026-12-10. Nothing here
is implemented. Reads with [PRINCIPLES](PRINCIPLES.md), DESIGN-ORDER.md and
HANDLES-DESIGN.md (all three are on their own docs branches today).

## Problem

Every allocating container operation returns `!T` today, so a function that
pushes in a recursion returns `!T` too and every caller tests and forwards the
error. In binary-trees `build` does this once per node
(`try buffer_push`, then `try build` twice, returning `!usize`).
The failure can only happen at the push, and nobody acts on it before the
whole build is done. The plumbing in between is pure cost and noise.

## Design in one page

1. An allocating operation on a container **never fails at the call site**. It
   returns `T`, not `!T`.
2. When its allocation fails the container enters the **failed** state, the
   operation is a no-op, and it returns a sentinel if it returns a value.
   The state is sticky: every later length-changing write is also a no-op.
3. `try verify(c)` returns `!void`: the first recorded error, or success.
4. The checker tracks, per container place, whether it **may be unverified**,
   and rejects every *read* of such a place. A program can therefore never
   observe the contents of a container whose writes may have been dropped.
5. A call that takes `mut c` leaves `c` unverified for the caller unless the
   callee's inferred summary says otherwise.

```
fn build(nodes: mut Buffer(Node), depth: i32) -> usize {
    let index = nodes.len                        // len is readable (see below)
    buffer_push(mut nodes, Node {left: 0, right: 0})
    if depth > 0 {
        let left = build(mut nodes, depth - 1)
        let right = build(mut nodes, depth - 1)
        nodes[index].left = left                 // a write: allowed unverified
        nodes[index].right = right
    }
    return index
}

fn tree_check(depth: i32) -> !i64 {
    mut nodes = try buffer_reserve(Node, ((1 as usize) << ((depth + 1) as usize)) - 1)
    let root = build(mut nodes, depth)
    try verify(nodes)                            // the one failure point
    return check(nodes, root)                    // a read: needs verified
}
```

Precedents: Go `bufio.Writer` and `Scanner.Err`, C `ferror`, C++ `failbit`, IEEE
754 exception flags. None is compiler-enforced; forgetting the check is their
known bug class. Here forgetting it is a compile error at the first read.

## Semantics

**Sticky operations** (slice order in the plan): `buffer_push`, ByteBuf and
text builder appends, `slab_push`, map and set add/insert, and
`arena_reserve` / `allocator_reserve` carves. Constructors on the default
domain (`buffer`, `buffer_fill`, `buffer_reserve`, `clone`, `arena(bytes)`)
stay `!T` in this design: there is no container yet to hold the state.

**The failed state.** A container holds one error code: 0, or the first
failure (`allocation failed`, `buffer full`, the arena budget error). In the
failed state:

- an operation that would change `len` does nothing; an owning argument is
  dropped at once, exactly as if it had gone out of scope there;
- an indexed store `c[i] = v` with `i < len` is performed normally; with
  `i >= len` it does nothing and **does not trap** (the index may be derived
  from a dropped push; `verify` reports the failure). When the container is
  not failed, `i >= len` traps as today;
- `len` and `capacity` are exact: `len` counts the writes that happened.

These three points define the same contents on every backend, so cleanup
(`live_allocations()`) and a later `clear` agree everywhere.

**verify.** `verify(c)` takes the container read-only. On success `c` is
verified. On failure it returns the recorded error and `c` is **poisoned**:
its contents may hold sentinel-derived values and stay unreadable. The only
operations on a poisoned place are drop, `move` into a drop, and a reset
(`buffer_clear`, `arena_reset`), which clears the code and yields a verified
empty container.

### Reads and writes

| Operation | Class | Allowed when unverified |
|---|---|---|
| push, append, add, insert, carve | write | yes |
| `c[i] = v`, `c[i].f = v`, `s[id].f = v` | write | yes |
| `c.len`, `buffer_capacity(c)`, `arena_remaining(a)` | header read | yes |
| `clear`, `arena_reset` | reset | yes; result is verified |
| drop at scope end | none | yes |
| `c[i]`, `s[id]` as a value, `for x in c`, map lookup or `contains` | read | **no**, E280 |
| pop, remove, `move` of an element out | read | **no**, E280 |
| borrowing a view `[]T`, passing as a read-only argument, `clone`, print, `==` | read | **no**, E280 |
| compound store `c[i] += v`, `mut` projection alias `mut x = c[i]` | read | **no**, E280 |

`len` stays readable because builders need it (`let index = nodes.len`
above) and because it is truthful: it never counts a dropped write. A
program can detect a failure through `len`; it cannot be misled by it.

### Sentinel return values

| Operation | Sentinel | Why it is safe |
|---|---|---|
| `buffer_push`, appends | none (`void`) | nothing to misuse |
| map/set add returning "inserted" | `false` | a plain value; the map is unreadable until verify |
| `slab_push` | the slab's **scratch id** | see below |
| `arena_reserve(mut a, T, n)` | empty buffer, capacity 0, rooted in `a` | pushes to it fail into `a`'s code; reads need `a` verified |

**Slab ids.** HANDLES-DESIGN proves `s[id]` unchecked from the brand: every
id branded `s` is below `s.len`. A sentinel id breaks that proof unless the
unchecked access is still in bounds. So a slab always owns one extra element
past `capacity` (for a zero-capacity slab, a static per-type scratch element)
and the sentinel is the id of that element, branded `s`. Then:

- *writes* through any id branded `s` stay unchecked and in bounds; a store
  through the sentinel lands in the scratch element and is never read;
- *reads* through an id need `s` verified (E280). After a successful verify
  no push was dropped, so no sentinel exists and the H-proof holds unchanged;
- after a failed verify `s` is poisoned and every id branded `s` is dead, the
  same rule as "slab cleared" (HANDLES E242).

The scratch element holds no owning value at drop time: a sentinel store of an
owning element drops it instead. Plain `Buffer` has no scratch slot: its
indexed stores keep today's bound check, with the failed test on the
out-of-bounds path only.

## Typestate rules

Each container **place** (a local, a parameter, or a field path such as
`c.ast`, the place model HANDLES uses for brands) carries one state:

    V (verified)  <  U (may be unverified)  <  P (poisoned)        join = max

This is the same shape as `ownership.py`'s "possibly moved" join and runs in
the same walk as `origins.py` (`Origins.block`, `loop`, `check_defers`,
`check_read` / `check_write` already classify every access by root).

- **Creation.** A constructor result is V. An `arena_reserve` result takes
  the state of its arena.
- **Writes** move V to U. **Reads** require V, else E280 (U) or E284 (P).
- **verify.** `try verify(c)`: V afterwards. `verify(c) catch e`: the
  fallback sees P; the state after is the join of V and the fallback's exit.
- **Branches and match.** Join of the arms. **Loops.** Fixpoint; the lattice
  has height 3, so at most three passes, as `Origins.loop` iterates today.
  A loop that pushes and reads the same container needs a verify in the body
  or two loops; the hint says so.
- **Calls.** Function summaries (as origin summaries, solved over the call
  graph in `Origins.run`) record per `mut` container parameter: *needs V at
  entry* (the callee reads it before verifying) and *leaves V* (it is V at
  every normal return). Recursion starts from "does not need V, leaves U" and
  grows monotonically. Passing U where V is needed is E281. Without *leaves
  V* the argument is U after the call. Read-only parameters and views always
  need V; they are reads. A record passed `mut` applies this per container
  field path.
- **Error returns.** A `try` that leaves the function while a local is U is
  fine: the local is dropped. A `mut` parameter is U for the caller on the
  error path, which the call rule already assumes.
- **defer.** A deferred body is checked against the join of the states at
  every exit that runs it (`check_defers`). A deferred read of a container
  written after the `defer` is E280; `defer` cannot contain `try verify`.
- **Moves.** `let d = move c` carries the state. Returning a container, or
  storing it in a record field, an element or an enum payload, requires V
  (E282): states are not tracked through storage or return types. P cannot
  be moved except into a drop.
- **Exports.** An exported function needs V at entry for every container
  parameter and must leave `mut` ones V (E283); a foreign caller is unchecked.
- **Drop.** Dropping U or P is allowed and silent: nothing was read, so no
  result depends on the dropped writes.

Conservatism, stated: one state per place (no per-element or per-path-condition
state); joins lose correlation with booleans; storage and returns require V.

## Arenas and allocation domains

A container carved from arena `a` records its failures in `a`, not in itself:
growth inside a domain already routes to the domain (SPEC: Allocation
domains). Once `a` is failed every later carve or growth in `a` fails without
trying, so the surviving contents are a deterministic prefix regardless of
request sizes. `try verify(a)` verifies the arena **and every container whose
static provenance root is `a`** (`arena_provenance.py` has the roots). A parser
that fills ten arena collections verifies once:

```
mut a = try arena(1 << 20)
mut tokens = arena_reserve(mut a, Token, 0)
mut nodes = arena_reserve(mut a, Node, 0)
parse(mut a, mut tokens, mut nodes, source)
try verify(a)                    // tokens and nodes are now readable
```

`verify(tokens)` on an arena-rooted container is E285 with the fix "verify
`a`". `Allocator` authority forwards to its source: a helper taking
`mut Allocator` leaves the source U. `SystemAllocator` has no state; its
containers carry their own code. Fixed-region arenas (`arena_from_slice`) work
unchanged, so freestanding programs get the same rule with no heap.

## Existing fallible forms and migration

- The sticky operations change type from `!T` to `T`. `try op(...)` on one of
  them **keeps compiling** and means "do it, then `try verify` the container":
  the same error text, the same no-op on failure, and the container stays V.
  It reports **W280** with the fix. `op(...) catch e` is treated the same way.
- A new `uni.py fix` command (mechanical): delete the `try`; where the enclosing function
  then has no other `try`, change `-> !T` to `-> T` and delete the callers'
  `try`; insert `try verify(c)` before the first read the checker reports.
- "Ignoring an error-valued expression is rejected" is untouched: the sticky
  forms are not error-valued. The obligation moved from the call to the read.
- W280 becomes an error one release after all in-tree programs are migrated.

## New diagnostics

DESIGN-ORDER.md section 3 has E270-E279 reserved and nothing from E280. This
design takes **E280-E289, W280-W289**; the registry row is added with slice 1
(the registry file is not on `dev` yet).

| Code | Meaning |
|---|---|
| E280 | Read of a container that may be unverified; names the write or call that made it so; hint `try verify(c)` |
| E281 | Argument may be unverified but the callee reads it before verifying |
| E282 | Unverified container returned, stored or captured |
| E283 | Export takes or leaves a container unverified |
| E284 | Use of a container after its verify failed; only drop or reset is allowed |
| E285 | `verify` of an arena-rooted container; verify the arena |
| W280 | `try` or `catch` on a sticky operation (migration) |

## Lowering

One representation on all four backends: an error code **in the container
header** (in the arena header for arena-rooted containers). Measured below: a
side flag passed as an extra pointer saves 14M where the header form saves 74M.

- **Hot path of push:** `if (len == capacity) cold(c); else { data[len] = v; ++len; }`.
  No test of the code: a default-domain container fails only when
  `len == capacity` and never changes `len` afterwards (pops are reads), so
  *failed implies len == capacity* and the existing compare covers it.
- **Cold path** (out of line, `cold, noinline` in C; a separate function in
  Direct Wasm): if the code is set, drop the argument and return; else try to
  grow; on failure set the code.
- **Indexed store:** `if (i >= len) { if (!c.code) trap; } else store`. The
  code is read on the out-of-bounds path only.
- **verify:** one load and compare, then the existing `!void` return.

| Backend | Change |
|---|---|
| Interpreter | `error` attribute on the container object; the same rules executed literally; it is the oracle for parity |
| Native C | header word (or a tag bit in `capacity`, which the 64 MiB ceiling leaves free; chosen by the count gate in slice 3); cold helper per element type |
| Clang Wasm | the same C |
| Direct Wasm | same layout; cold block is a call to an out-of-line function; supersedes the fused `try push` path (docs/DIRECT-TRY-PUSH.md) for migrated code |

Views `[]T` are `(data, len)` and do not change. Layout manifests
(`module.layouts.json`) change if the header word is chosen.

## Performance model and prototype measurement

Per sticky operation the cost is the capacity compare that exists today. What
goes away is per call: building the error result, the caller's test of it,
and the wider return value. What is added is one verify per build.

Prototype: phase12's emitted C for binary-trees (`uni.py build --release` at
origin/perf/phase12, `module.c` kept), `build` hand-edited, same clang flags
(`-O3`), input 17, user-space instructions by `perf_event_open`, stdout
identical (md5) in every row. A second build with capacity one short takes
the failure path: same output and exit status as phase12 for both sticky forms.

| Variant | Instructions | vs phase12 |
|---|---|---|
| phase12 (`try buffer_push`, error up the recursion) | 1,606.8M | |
| sticky, side flag passed as an extra pointer | 1,592.6M | -14.2M |
| **sticky, code in header, checked indexed store** | **1,532.7M** | **-74.1M (-4.6%)** |
| sticky, header, unchecked store (what Slab scratch ids allow) | 1,472.9M | -133.9M |
| reference only: no capacity compare, unchecked store (unsafe) | 1,383.2M | -223.7M |
| C at `-O3` | 1,266.3M | -340.5M |

Reading: the sticky form alone closes 74M of the 341M gap on this code, not
the 175M the motivation estimated from an earlier build; phase12's packed
internal results had already made the plumbing cheaper. With handles the two
compose to 134M. The remaining 207M is the capacity compare (90M, removable
only by a reserve-proves-capacity proof, a separate design) and 117M outside
`build`. Wasm is not measured yet; slice 3 measures both Wasm backends.

## Slab prototype measurement and recommendation (2026-12-10)

Second prototype, on the program the design is aimed at now: binary-trees over
`Slab(Node)` with the niche child layout
(`benchmarks/programs/binary-trees/main_slab.uni` at origin/feat/slab-niche,
ca7458a). No compiler change: the emitted C was edited by a script. Scripts and
raw results are on branch `perf/sticky-slab-proto` (51f2e28) in
`benchmarks/programs/sticky-slab-proto/`: `patch.py`, `gap.py`,
`counts.json`, `gap.json`.

Sticky form (`s1`): `build` returns `Id(Node)`, not `!Id(Node)`;
`slab_push` is `if (len == capacity) cold(s); else store`; the cold helper
(`cold, noinline`) sets a `failed` word in the slab header and returns the
scratch id (`capacity`; both `slab_reserve` sites allocate one extra
element); stores through ids stay unchecked; `tree_check` and `run` test
`failed` once after `build`. Reference (`s2`): `s1` with the capacity
compare deleted, unsafe.

Commands (OUT is a scratch directory; `in17` holds `17\n`):

```
python3 uni.py build benchmarks/programs/binary-trees/main_slab.uni --release --target native --native-artifact exe -o OUT/base
python3 benchmarks/programs/sticky-slab-proto/patch.py OUT
clang -std=c11 -O3 -g -ffp-contract=off -fno-fast-math -Wall -Werror -Wno-unused-variable -Wno-unused-function -fPIC OUT/V.c -lm -o OUT/V.bin    # the flags of OUT/base/.native-cache/build.json
clang -std=c11 -O3 -g -Wall -Wextra benchmarks/programs/binary-trees/main.c -o OUT/c.bin -lm
python3 native_instruction_profile.py OUT/V.bin --input OUT/in17 --json    # origin/chore/measurement
python3 benchmarks/programs/sticky-slab-proto/gap.py MEASUREMENT_CHECKOUT OUT
```

Exact user-space counts, one run each (`counts.json`); stdout md5 equal to
the compiler's build and to C in every row:

| Variant | Instructions | Branches | vs base | Gap to C |
|---|---|---|---|---|
| base, compiler's `program` | 1,495,771,855 | 232.4M | | 229.5M |
| base, `module.c` rebuilt as one file | 1,495,772,013 | 232.4M | +158 | 229.5M |
| **s1 sticky `slab_push`** | **1,376,758,283** | 202.6M | **-119.0M (-7.96%)** | **110.4M** |
| s2 reference: no capacity compare (unsafe) | 1,301,741,471 | 172.6M | -194.0M | 35.4M |
| C at `-O3` | 1,266,314,585 | 163.1M | | |

Failure path: with `tree_check`'s capacity one short, base and s1 both exit 1
with identical stdout (`base_short.c`, `s1_short.c` from `patch.py`; run
by hand, not recorded in a file).

Per function against C (`gap.json`; IP sampling every ~4.0M instructions,
1,032 to 1,300 samples per program, share times the exact total, so each row
is an estimate with a standard error of about 1.4 points, about 20M):

| Function | base | s1 | s2 | C |
|---|---|---|---|---|
| build | 1,011.9M | 885.8M | 817.1M | 800.5M |
| check (with tree_check) | 465.2M | 458.9M | 468.6M | 435.8M |
| libraries and other | 18.7M | 32.0M | 16.0M | 30.1M |

Reading:

- Sticky closes 119.0M of the 229.5M gap (52%). That is more than the 74.1M
  of the Buffer prototype above because slab stores are already unchecked, and
  close to that table's 133.9M "header, unchecked store" row.
- What remains is 110.4M: 75.0M is the capacity compare (s1 to s2, exact),
  35.4M is everything else. The sampler puts the rest in `check` (about
  23M to 33M over C, at the edge of its error) and leaves `build` at C's
  level once the compare is gone (817M against 800M, inside the error).
- So after sticky, the capacity compare is the only large item left in
  `build`. It needs the reserve-proves-capacity proof, not this design.

Not measured: Clang Wasm and Direct Wasm; the tag-bit encoding (the prototype
uses a header word, slab header 24 to 32 bytes); any program other than
binary-trees; wall time. The scratch element is hand-written here, not the
general rule (a zero-capacity slab is not exercised).

### Recommendation: yes, for the slab and buffer path, gated per slice

Implement slices 1 to 3 and 7. Decide slices 4 to 6 (migration tool,
ByteBuf, maps, arenas) after slice 3 has reproduced the number in the
compiler and both Wasm backends are measured. By principle:

1. **Safety by default: holds.** The prototype needed no unchecked access
   that the brand proof did not already give; the sentinel store stays in
   bounds through the scratch element. The whole safety case rests on the
   typestate analysis (slice 1), which is unbuilt: it lands first and alone.
2. **Checks proven away: holds for slabs, weaker for buffers.** On the slab
   path no check is removed or relaxed; the capacity compare stays (75.0M).
   The relaxed out-of-bounds store is a Buffer-only rule and still needs its
   SPEC argument.
3. **One meaning, every backend: unproven.** Only native was prototyped. The
   failed-state rules are exact, but parity is a claim until the differential
   fixtures of slice 2 run on all four backends.
4. **Performance, measured honestly: holds.** -7.96% instructions and 52% of
   the gap to C on the target program, exact counts, with the unsafe bound
   (s2) showing what sticky cannot reach. One program, one backend.
5. **Explicit over implicit: the cost.** A push no longer shows that it can
   fail. This measurement does not change that trade; it shows what it buys.
6. **Zero cost when unused: open.** The header word grew every slab by 8
   bytes here. The tag bit or a count gate on a no-push program must settle
   it in slice 3 before the layout is fixed.
7. **Standards: unaffected.**
8. **Measure, then decide: met for the decision to start**, not for the
   later slices. Gate for slice 7: `main_slab.uni` native at most 1,380M
   instructions at depth 17 (prototype 1,376.8M), output identical.

The case against, stated: about 2,300 lines and a new whole-program analysis
for one benchmark's 8%. If slice 3 does not reach the gate in the compiler, or
Wasm shows no gain, stop there; slice 1 alone changes no semantics.

## Developer experience

**Reading.** A reader sees where failure is handled: the `try verify` line.
Signatures get shorter (`-> usize` instead of `-> !usize`) and say what the
function computes. The cost: a bare `buffer_push` no longer shows that it can
fail. Mitigation: every sticky operation takes `mut`, and E280 names the write.

**Writing.** Write the builder with no error handling; the compiler points at
the first read and offers the verify. Typical diagnostic:

```
error[E280]: 'nodes' may be unverified here
  --> bt.uni:27:18
   |
26 |     let root = build(mut nodes, depth)
   |                ------------------------ 'build' may push to 'nodes'
27 |     return check(nodes, root)
   |                  ^^^^^ read of a container whose writes may have been dropped
   = fix: insert 'try verify(nodes)' before this line
```

**Scalability.** No annotations: summaries are inferred, as origins and
brands are; only exports are constrained (E283). A change in a callee can turn
a caller's read into E280, at the read, with the call named. Storing containers
in records works through field paths; containers inside containers must be
verified before they are stored (E282), which keeps the state out of the type
system. The main friction is a loop that pushes to a container and reads it
in the same pass (`buffer_push(mut out, v)` then `out[out.len - 1]`): E280.
The fixes are `try verify(out)` in the loop (one load and compare per pass,
still cheaper than today's `try`) or testing the value before the push.

## Comparison

| Language | Allocation failure | Difference here |
|---|---|---|
| Rust | `Vec::push` aborts on OOM; `try_reserve` returns `Result` per call | recoverable without a per-call result; no abort |
| Go | panics (fatal) on OOM; `bufio.Writer` is sticky for I/O with an unenforced `Flush`/`Err` | same sticky model, the check is enforced |
| Zig | `try list.append(a, x)` per call, error unions up the stack; `appendAssumeCapacity` is unchecked | one check per build, and no unchecked form needed |
| C++ | `bad_alloc` exception (zero-cost tables, unwinding); `failbit` on streams is sticky and unenforced | no unwinder, no hidden control flow |
| Swift | traps on OOM | recoverable |
| C | `malloc` returns NULL, `ferror` is sticky; both unenforced | enforced |

## Principles check

1. **Safety by default.** No new undefined behaviour: unchecked slab stores
   stay in bounds through the scratch element; buffer stores stay checked;
   reads of dropped-write contents are rejected statically. Conservatism is
   stated under Typestate rules.
2. **Checks proven away.** One check is relaxed: an out-of-bounds store does
   not trap when the container is failed. The argument (contents unreadable
   until a verify that then fails) goes into SPEC.md with slice 2. No other
   check is removed; the capacity compare stays.
3. **One meaning, every backend.** The failed-state rules are exact (which
   writes happen, when arguments drop, `len` frozen), so results, traps and
   `live_allocations()` agree. Slices land on all four backends at once.
4. **Performance, measured honestly.** -4.6% native on binary-trees, less than
   estimated; table above, gap to C still 266M and its causes named.
5. **Explicit over implicit.** Weakened at the call (a push no longer shows
   that it can fail) and kept at the boundary (`verify` is explicit, `mut`
   marks every write, the checker forces the check before any read). This
   trade is the decision the owner approved; it is recorded here.
6. **Zero cost when unused.** A program with no sticky operation is unchanged
   if the tag-bit encoding is chosen; with a header word, containers grow by
   8 bytes, which the count gate must show is free or the tag bit is used.
7. **Standards.** No standard governs this; the model follows the sticky
   error convention of C stdio, C++ iostreams and IEEE 754 flags.
8. **Measure, then decide.** Prototype measured before the design was
   written; the lower-than-expected result and the side-flag negative result
   are in the table.

## Benchmarks that gate it

- binary-trees native: at most 1,535M instructions at depth 17 after slice 3
  (prototype 1,532.7M), output identical.
- `bench_changed.py --base origin/dev --candidate HEAD --max-count-increase 1`
  on every program that pushes (binary-trees, the compiler workload, config
  benchmarks): no program regresses by more than 1% on any backend.
- Direct Wasm and Clang Wasm instruction profiles for binary-trees
  (`wasm_instruction_profile.py`) recorded before and after slice 3.
- A zero-cost row: a program with no sticky operation executes the same counts.

## Test plan

- Checker: one accept and one reject fixture per rule above (branch join,
  loop fixpoint, defer, error return, move, storage, export, recursion
  summary, arena root, poisoned use, reset).
- Runtime, all four backends through the differential harness: push failure
  at each position of a small buffer; arena budget exhausted mid-build;
  owning elements dropped on a failed push (`live_allocations()` returns to
  0); out-of-bounds store traps when not failed and does not when failed;
  slab sentinel stores; verify error text equals today's `try` text.
- Migration: every existing `try push` fixture compiles with W280 and gives
  identical output; `uni.py fix` output compiles clean.
- Fuzz: seeded programs with allocation failure injected at the nth request.

## Implementation plan

| Slice | Content | Files | Size |
|---|---|---|---|
| 1 | Typestate analysis behind a flag, no semantic change: states, joins, loops, defer, summaries; E280-E284; registry row | origins.py, ownership.py, frontend.py, tests | 400 lines |
| 2 | Sticky `buffer_push` and `verify` on the interpreter; SPEC text and the relaxed-store argument; differential fixtures | runtime.py, frontend.py, SPEC.md | 300 lines |
| 3 | Native C, Clang Wasm and Direct Wasm lowering for Buffer; header word vs tag bit decided by the gate; binary-trees migrated | backend.py, backend_ops.py, direct_wasm.py | 400 lines |
| 4 | W280 and `uni.py fix`; migrate in-tree programs | frontend.py, uni.py | 300 lines |
| 5 | ByteBuf and text builder appends, map and set | backend_sequence.py, library | 300 lines |
| 6 | Arenas and `Allocator`: code in the arena header, verify-once, E285 | backend_arena.py, arena_provenance.py | 400 lines |
| 7 | Slab scratch element and sentinel id (after HANDLES slice 1) | with HANDLES | 200 lines |

## Open questions for the owner

1. **The name `verify`.** Every benchmark program exports `fn verify` and the
   CLI has `uni.py verify`. A builtin of that name collides with user
   declarations (E104). Options: resolve `verify` as the builtin only when the
   argument is a container; or spell it `checked(c)` / `buffer_verify`.
2. Sticky constructors (`mut b = buffer_reserve(T, n)` born failed instead of
   `!Buffer`) would remove the remaining `try` in builders. Deferred: it makes
   every container start life possibly unverified.
