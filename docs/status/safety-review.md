# Safety review: what was attacked and what is left

Status: started 2026-12-14. This page is the project's own record of attacks on
ownership, origins, cleanup and the `unsafe` border on four backends, made by
agents inside the project. These results are evidence, not a proof.

The hashes name the commits that were attacked. Most are branch commits, which
`dev` holds only squashed.

## Areas

| Area | Attacked at | State |
|---|---|---|
| Borrowed data: stored views, origins, view results, target files, large arrays | 08e7d3ef | done; findings 1 to 5 |
| Redirected `mut` slices keep their storage in place | 59dbcfc5, 12bb7ea6, 1c5bd9b9 | at 12bb7ea6, about 110 hand programs and no finding; at 1c5bd9b9, 2,000 random programs: all 322 with a bad access were refused, and the 974 accepted ones gave the expected result on every backend and with AddressSanitizer. 689 sound programs were refused too |
| `allocator_of` and arena origins | 097dd091, a2028b13 | no unsound program; not tested: a custom native provider or tasks with the one-line form |
| Tasks and spawn rules | 99a3b016 | 1,520 random programs compared with a model, and ThreadSanitizer |
| File capabilities | c5052f9d | no escape, loss or leak; six smaller findings, reported |
| Files on WASI | f81266fd | reviewed |
| C exports | 4c8dd10f, db244898 | reviewed, failing cases added as tests |
| Facts given to Clang, permissions | 31d6210a, fb9a534e | reviewed once, without random programs in release mode |
| Removed bounds and overflow checks | f31bb101, 911f9447, 1c5bd9b9 | findings 6 to 8, corrected. Since then a nightly run compares random programs at the limits of these checks on all backends, in debug and release. At 1c5bd9b9, 33,500 generated tests gave the interpreter's result on Clang Wasm. Open: `--no-trap` builds |
| `unsafe`: `Ptr`, `c.slice_from`, C imports and callbacks | | open: no attack yet. The duties of the author are now in SPEC.md, "base:c types, pointers and callbacks". The gap that E214 was not checked in an imported module is closed (#335, [C handles](../design/c-handles-design.md)) |
| Cleanup and ownership: partial moves, failure in the middle of construction, `Cleanup` order | 6e4ea52b, 536e3c52, b08afc06 and later | random programs compared with a model, [below](#random-programs-about-ownership): one finding (9), corrected. Open: what that model leaves out |
| Slabs, pools and ids | f31bb101 | 17 hand programs with a stale or foreign slab id, all refused; pools and random programs are open |
| Incremental compiler against a full check | | partly: `tests/test_module_store.py` compares random edits of three small modules, some of which change what a result borrows, with a check of the whole program. Open: larger random programs |

## Findings of the borrowed data review

| | Finding | State |
|---|---|---|
| 1 | Use after free: a buffer could grow under a `mut` slice redirected to it | refused since 59dbcfc5 |
| 2 | Safe code writes to read-only bytes, also of a string literal | refused since 12bb7ea6 |
| 3 | A whole array replaced under a redirected slice: the interpreter read the old array, compiled code the new one | refused since 59dbcfc5 |
| 4 | After 59dbcfc5, two gaps without a memory error: the rule does not hold over a loop that comes back, and a record with a `mut` slice and a read-only view of the same bytes changes that view | refused since 12bb7ea6 |
| 5 | Clang Wasm stops with R011 after 20 recursive calls that pass `[200]i32` by value; the other backends finish | closed by decision: Clang Wasm has the same 64 KiB stack as Direct Wasm; the program ends with R011 on both (tests/test_trap_reports.py). Since #336 a debug Clang module with recursion has a larger stack ([HOST-ABI.md](../../HOST-ABI.md)) |

Finding 1, with `bytes` of the caller behind `out`:

```crank
fn rest(out: mut []u8) -> mem.Error!void {
    mut heap = system_allocator()
    mut own = try buffer.fill(mut heap, 64, 1 as u8)
    out = own[0..]
    try buffer.grow(mut own, 5000)
    let other = try buffer.fill(mut heap, 64, 5 as u8)
    out[40] = 99
    print(other[40], own[40])
}
```

Compiled code printed `99 1`: the write reached `other`.

Finding 2. With a literal as `text`, native code dies with signal 11 and the
other backends go on:

```crank
type Writer { out: mut []u8, n: i32 }

fn write(out: mut []u8, text: []u8) {
    out = text[0..]
    mut writer = Writer { out: out[0..], n: 1 }
    writer.out[0] = 65
}
```

## Findings of the removed checks review

Each is a check that compiled code left out although it could fail. The
interpreter stopped in every case. The corrections are on `dev`, with tests in
`tests/test_missing_checks.py`.

| | Finding | Where | State |
|---|---|---|---|
| 6 | Out-of-bounds read and write: an index kept its proof after a loop left by label from an inner loop, or after a deferred call that writes the index | Direct Wasm | corrected by 26050ef0 |
| 7 | `i += 1` under `i <= 18446744073709551615` wraps to 0 | Direct Wasm; native and Clang Wasm since 8e95e25b | corrected by 8481a611 |
| 8 | `v = v * 10 + d` under a limit on `d` loses its check when the body writes `d` twice; with `i32` this is undefined behaviour in C, and release printed 4219603968 | all compiled backends | corrected by 911f9447 |

Finding 6, where `s` has four elements and `m` is 4:

```crank
assert(i < s.len)
outer: while n < 2 {
    n += 1
    while true {
        i = m
        if n == 2 { continue outer }
        break
    }
    i = 0
    assert(i < s.len)
}
s[i] = 9
```

Hand programs without a finding, on the interpreter, native debug and release,
Clang Wasm and Direct Wasm:

- loops left by `break`, `continue` and `catch`, and range loops whose end changes in the body
- an index changed by a call, a closure, an assignment of its record, or inside the condition itself
- lengths compared with each other, remaining lengths, and an index returned by a function
- sums of slices at their limit and one past it, for five integer types and for counters in an array
- values narrowed by a comparison, casts, squares under `sqrt`, and counts of recursive calls
- ranges `a..a + k` and indexes `i - k` that wrap
- two arguments over one place, which would break `restrict`: refused by the checker

At 911f9447, 6,300 generated tests gave the interpreter's result on Direct
Wasm, 4,048 of them also on native debug. The same generators report findings
6 and 8 on f31bb101.

## Random calls that read what they lend

`tools/checks/plain_arguments.py` writes random calls that lend a place as `mut`
and read the same variable in a later argument: places, literals and results of
calls, some with an inner call that changes the variable, and some with new values
before the `mut`. Its own model gives the expected output or the reason for a refusal.
`tests/test_plain_arguments.py` runs a fixed set of seeds. On 2026-12-25 it ran 1,000
programs on the interpreter, native with sanitizers, release, Clang Wasm and Direct
Wasm: 735 accepted, 265 refused, no finding.

## Random records lent beside views of the same bytes

`tools/checks/view_records.py` writes random programs that lend, change and
replace records with read-only views while other views of the same storage, or of
storage inside the record, are used later. Its model knows for each view whether its
storage was written since, and what each read prints. `tests/test_view_records.py`
runs a fixed set of seeds, and shows that a rule without the record's own storage
is found. On 2026-12-25 it ran 1,000 programs on the interpreter, native with
sanitizers, release, Clang Wasm and Direct Wasm: 672 accepted, 328 refused, no finding.

## Random views that calls return, beside writes

`tools/checks/returned_views.py` writes random helpers (branches, loops, calls of each
other, direct and mutual recursion, error results) and a caller that keeps the slices and
`ref`s they return, writes fields, arrays, buffers and whole records, and reads again. Half
of the programs aim at what a kept view shows, a quarter only at other fields. Its model
knows for each view whether its storage was written since, and what each read prints.
`tests/test_returned_views.py` runs a fixed set of seeds, shows that a rule that looks at one
of two fields is found, and compares what the opt-in replay of the IR (`--verify-ir`) says
about each helper with what the model saw. On 2026-12-25 it ran
1,200 programs on the interpreter, native with sanitizers, release, Clang Wasm and Direct
Wasm (424 accepted, 776 refused) and 6,000 more through the checks only: no finding.

With `--moving` the programs also have `mut` views that are set again in branches, loops,
helpers, closures and shared match arms, records that hold a `ref` beside a view, and arrays
and buffers that end with an inner block. `tests/test_moving_views.py` plants five faults in
the rule: the replay finds three, the model the other two. On 2026-12-25 it ran 900 such
programs on the five backends: 330 accepted, 570 refused, no finding.

The replay has a budget for each view and stops with an error when helpers are nested too
deep for it: 1 of those 6,000. Such a program is right and compiles without `--verify-ir`.

## Random fields of one record lent together

`tools/checks/field_arguments.py` writes random helpers that write through their `mut`
parameters between reads of the others, and calls that pass them fields of one record (also
behind its references and views), whole records and the locals that the references show. Its
model knows which storages the arguments of a call share. A refusal of fields that are apart
is a finding too. `tests/test_field_arguments.py` runs a fixed set of seeds, and shows that three
wrong rules are found. On 2026-12-25 it
ran 1,000 programs on the interpreter, native with sanitizers, release, Clang Wasm and Direct
Wasm: 848 accepted, 152 refused, no finding.

## Random programs about ownership

`tools/checks/ownership_programs.py` writes random programs about moves, partial
moves, `defer`, failing calls and `Cleanup`. A model that shares nothing with the
compiler gives the expected output with every cleanup, or the first wrong step.
`tests/test_ownership_programs.py` runs a fixed set of seeds.

Five other generators in `tools/checks` compare each backend with a Python model:
`number_programs.py` (integer arithmetic at the limits of every width, with traps),
`branch_programs.py` (places that several branches read and write),
`closure_programs.py` (closures that are passed, forwarded and stored),
`order_programs.py` (indexes and ranges whose operands change their base) and
`task_sharing.py` (what tasks may share, also under the thread and address
sanitizers). Seven more do the same for one part of the language each:
`simd_programs.py` (every element type, lane count and operation of the vectors),
`error_programs.py` (errors with data, `try`, `catch`, `defer` and cleanup),
`arm_programs.py` (arms that several variants with fields share),
`record_programs.py` (the end of large records, and allocations after it),
`dyn_programs.py` (borrowed trait views), `channel_programs.py` (`core:sync` and
cancellation, also under the thread sanitizer) and `module_programs.py` (function
values of other modules). `text_match_programs.py` has no model: it compares `match` on text
with the same chain of `if`, which the compiler must accept or refuse alike.
`tests/test_program_generators.py` runs a few seeds of each.

On 2026-12-24 it ran 6,000 programs on the new borrow rules and 600 on the final
branch. No wrong program was accepted. Compiled code showed no leak, no double
cleanup and no wrong order, except finding 9:

| | Finding | State |
|---|---|---|
| 9 | A payload that a `match` arm leaves unbound was never destroyed in compiled code, when a consuming `match` had another arm that binds its payload | corrected by 6a0d9f17 |

Limits of these runs:

- They did not cover tasks, arenas, views, closures and generic types.
- The model was adjusted to the compiler in four places about when a value ends. An
  error of the compiler in one of those places would not show.

## New random programs every night

`.github/workflows/fuzz-nightly.yml` runs `tools/checks/nightly_safety.py` in six jobs beside the
differential fuzzer. Run N takes the seeds from N000000 on, so no two nights test the same programs,
after a small fixed range from 0. `nightly_safety.py --list` names the generators of each job. A finding
fails the job; the summary of the job has the counts, the command that repeats it, and the artifact the
program, shrunk where the generator can. No issue is opened.

Three generators exist only for it, and came from the reviews of borrowing and of destruction:

- `stale_views.py`: views, references and records with references that a later write makes stale. Half of
  the programs are directed: a value is made, what it shows is written, and it is read.
- `temporary_views.py`: 40 ways to a view through a temporary value, such as `str_of(cur(view(d.text)))`,
  while another operand writes. At badf463c the first program found the use after free that was corrected later.
- `destruction_programs.py`: nested owners in records, enums, arrays, buffers and closures. Each program runs
  again with a failure at each of its first points. Every value ends once, no storage stays, and a pattern
  `_` does what a name that is given away at once does. At 200841cc it found that Direct Wasm frees twice.

`tests/test_memory_safety_programs.py` plants one fault for each of them and shows that it is found.

## Method

A generator writes random programs together with a small memory model. The model
knows for every view its storage, that storage's version, and the expected result.

- The model sees a stale access: the checker must refuse the program.
- The model sees none: an accepted program must give the model's result on the
  interpreter, native, Clang Wasm, Direct Wasm and an AddressSanitizer build.

At 08e7d3ef this covered 2,024 programs with views. All 924 with a stale access
were refused, and 515 accepted ones gave the expected result on native, the
sanitizer build and the interpreter; about half of them also ran on both Wasm
backends. Generators of this kind for redirected slices, bounds and sums are in
`tools/review/`; `tests/test_review_generators.py` runs 20 seeds of the slices and two of the others.
