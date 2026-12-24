# A private edit in 200 ms (design)

Status: agreed, 2026-12-24. Nothing here is built. It continues slices F and G of
[module interfaces](module-interfaces-design.md). Measurements are for commit 6ef25560.

**Recommendation.** Build the compiler session on the module store that `crank check --cache on`
already uses, and keep it in memory. An edit then checks, lowers and emits one module. Inside that
module, keep the copies of other modules' functions, which an edit of its bodies cannot change.
Do not extend the per-function reuse of today's sessions.

A *private edit* changes function bodies of one module and nothing that an importer can see.

## 1. What an edit costs today

One process, one edit at a time, AMD EPYC-Rome, Linux, Python 3.14.0, otherwise idle host. "Session" is
`CEmissionSession.emit`, from the edit to the C text. "Store" is `ModuleStore.check_modules` in a
process that stays alive: it checks, lowers and analyses, but keeps no lowered code and emits no C.

| Edit | Session, M instructions | Session, ms | Store, M instructions | Store, ms | Modules rechecked by the store |
| --- | ---: | ---: | ---: | ---: | ---: |
| kv, `main.crk` | 3,918 | 948 | 872-897 | 158-181 | 1 of 30 |
| kv, `store.crk` | 3,882 | 912 | 1,117-1,149 | 231-262 | 1 of 30 |
| kv, `commands.crk` | 3,825 | 942 | 186-189 | 39-40 | 1 of 30 |
| edit-reuse, four edits | 2,199-2,273 | 486-498 | 80-377 | 25-101 | 1 of 20 |
| generated, 5,000 lines | 2,927 | 546 | 355-356 | 71-77 | 1 of 10 |
| nothing changed | | | 21-56 | 9-12 | 0 |

Session figures are medians of three. Store figures are one edit and its way back, with timers in the
store, so they are slightly high. A separate run of the kv `store.crk` edit, nine times on one CPU, had a
median of 831 ms. Earlier reports said 550-600 ms; that was not seen again, and this design does
not rely on it.

Where those 831 ms go, by compiler phase (exclusive time, mean of four edits):

| Phase | ms | With one module at a time |
| --- | ---: | --- |
| First check of every body | 232 | the edited module |
| Arena provenance, origins, liveness, ownership and smaller analyses | 176 | the edited module |
| Specialization, lowering and the check after lowering | 136 | the edited module |
| C emission and backend setup | 117 | the edited module, and a program step |
| Import resolution and parsing | 76 | the edited module; the import graph is walked again |
| IR verification | 25 | the edited module |
| Compiler identity, manifest, reclaiming the last request, other | 58 | stays, in part |

The session walks the whole program in almost every phase. No single phase is large enough: removing
the largest one completely would still leave about 600 ms.

## 2. Why modules and not functions

| | One record per function, in today's sessions | One record per module, in the store |
| --- | --- | --- |
| Dependencies | must be recorded by every pass: a body check also asks for generic instances, creates closure copies and marks allocator use | the module gets interfaces, so it cannot read another module's body |
| Evidence | works for restricted functions only | built, used by `--cache on`, with random edit tests and `--cache verify` |
| Whole-program passes | still run on everything | run on one module |
| Measured | carrying more verdicts per function: 3.7% on kv, a loss of up to 2% on some edits | the table above |
| Weak point | many small keys | one large module costs its whole size |

The weak point is real: `store.crk` alone takes 231-262 ms. Its lowered code is:

| Edited module | Own functions | Copies of other modules' functions |
| --- | ---: | ---: |
| `store.crk` | 21, 30% of the nodes | 47, 70% |
| `main.crk` | 26, 80% | 54, 20% |
| `commands.crk` | 8, 91% | 5, 9% |

So a second layer keeps those copies (section 4). It stays inside the module's own record.

## 3. Layer 1: keep the lowered module

`CheckedModule` already holds what importers read. It also keeps:

| Part | Content | Read by |
| --- | --- | --- |
| Lowered functions | own functions, tests, and the instances this module asked for | program step |
| Requests | for each instance: generic declaration, type and constant arguments, first request in source order | program step |
| Program facts | records and layouts used, runtime features (arenas, files, tasks, float printing), exports, call edges | program step |
| C text | per function, with the types, constants and helpers it uses | program step |

The lowered code is frozen: a caller that wants to change it gets a copy.

**Program step.** It joins the modules in the order of a clean build:

1. Walk the modules in dependency order and take their functions.
2. Give each instance to its first request in that order; other modules' equal copies are dropped.
   Two copies with the same identity but different content are a compiler error.
3. Run what needs the whole program: permissions, recursion across modules, C symbols, call counts for
   single-call inlining, linkage, and the choice of runtime parts.
4. Assemble the C units. A module whose text and facts did not change keeps its unit unchanged, so
   Clang's object cache hits as well.

Names must not depend on the order of the edit. The store keeps a module's number for its lifetime,
and emitted C names already come from module paths, so C is compared byte for byte and IR after
renaming.

## 4. Layer 2: keep copies inside an edited module

A copy of another module's function depends on that function's declaration and body, the arguments, and
the facts of what it calls. It does not depend on the bodies of the module that asked for it. Key:

    generic declaration digest, arguments, digests of every declaration and fact its check read,
    compiler identity, check options

| Kept | Not kept |
| --- | --- |
| instances of generic functions, methods and default methods of other modules | copies made for closures: their body depends on the caller |
| their checked and lowered body, analysis results and C text | an instance whose arguments name a type declared in the edited module, unless that declaration is unchanged |

Measured on twelve private edits of kv and edit-reuse: all 139 copies in the rechecked modules had the same
lowered code before and after the edit, compared with bindings renumbered. The same comparison does find the edited
functions. This shows that the reuse is worth having; it does not prove that the key above is complete.

`ModuleUnit` hands out every foreign declaration through `take`, so what an instance read can be recorded
in one place. If an instance reads anything that does not pass through it, layer 2 is not sound and stops
there; layer 1 does not depend on it.

## 5. Budget

Estimates for the kv `store.crk` edit, the most expensive one measured. Only the first two rows are measured.

| Step | Now in the store | Layer 1 | Layers 1 and 2 |
| --- | ---: | ---: | ---: |
| Import graph, reading and hashing sources | 12 | 12 | 12 |
| Parse, check, lower and analyse one module | 220-250 | 220-250 | 80-110 |
| Compiler identity check | - | 15 | 15 |
| C of one module | - | 15-30 | 10-15 |
| Program step | - | 20-40 | 20-40 |
| **Total, ms** | **231-262** | **280-350** | **140-190** |

Layer 1 alone should bring `main.crk` to about 210-270 ms, and the other projects under 200 ms. The program step is the least certain row: it must
not walk function bodies, or it becomes today's session again.

## 6. What stays slow

| Case | Behaviour |
| --- | --- |
| An edit with an error | the store only answers "no fault", so the ordinary check writes the message: about the cost of today |
| `own fn`, `closure_in`, C declarations, files per target, an arena held by a task | the whole program is compiled, as with `--cache on` |
| An edit of an exported signature or generic body | the module and every module that used it |
| The first request | about today's cold cost, plus keeping the records |

The 200 ms goal is for private edits without an error. A fast answer for errors needs proof that the
store's own diagnostics equal the ordinary ones; that is a separate design.

## 7. Correctness

**Rule.** Every answer equals a clean build: same C bytes, manifest and warnings, same IR after renaming,
and the ordinary diagnostics for any fault.

| Guard | What it catches |
| --- | --- |
| A verify mode recompiles every kept part and compares; a difference is a compiler error naming the module and part | a key that misses something |
| Random edit sequences on kv, edit-reuse and generated projects: bodies, signatures, generics, imports, traits, errors and reverts | wrong reuse over several steps |
| One edit for each kind of fact | an importer that is not rechecked |
| Remove one part of each key: the random test must fail | a test that cannot find the fault |
| All of `tests/pass` and `tests/reject`, with up to six edits each, against a clean build | rare language features |
| A failed request publishes nothing | an error hidden by an older success |

## 8. Slices

| # | Slice | Accept when | Stop when |
| --- | --- | --- | --- |
| 1 | A resident store as a measured benchmark: private edits on the three projects, instructions and ms | the table of section 1 is reproduced by a checked-in tool | - |
| 2 | Keep instances inside a module (layer 2), for the check only | the kv `store.crk` recheck falls by 40% or more; verify mode and random edits pass | an instance reads something outside `take`, or the gain is under 20% |
| 3 | Keep lowered modules and join them (slice F) | IR equals a clean build on the corpus; a body edit lowers one module; the program step takes at most 40 ms on kv | the step must walk bodies |
| 4 | C per module (slice G) | C bytes equal a clean build; a body edit emits one module; the 200 ms goal is met on the three projects | - |
| 5 | Remove `SemanticSession`, `FunctionReuseSession` and `CEmissionSession` | benchmarks and tests use the new session; no edit is slower than before | - |

Slice 2 comes first because it also makes `crank check --cache on` cheaper today, and because it tests the
riskiest assumption at the lowest cost. Each slice is one pull request that can be reverted alone.

Limits for every slice: no instruction count of a compiled program rises, a cold build costs at most 1% more,
and memory held after an edit on kv stays under 20 MB (today the session holds 10.3 MB and the store 4.3 MB).

## 9. Decisions

Agreed by the owner on 2026-12-24.

| # | Question | Decision |
| --- | --- | --- |
| Q1 | Is the goal 200 ms to the C text, or to a finished binary? | To the C text. Clang's time for the edited unit comes on top and has not been measured here |
| Q2 | May an edit with an error stay slower at first? | Yes; it needs its own design |
| Q3 | Remove the old sessions in slice 5? | Yes, once the new session replaces them. Two reuse systems double the risk (module interfaces, Q4) |
