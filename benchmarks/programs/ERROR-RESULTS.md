# Direct Wasm scalar error results

Constructing eligible `!T` returns in the caller’s existing output slot reduced the expression module from **7,329 to 6,927 bytes** (402 bytes, 5.5%). A plain `!i64` success removed a 32-byte temporary and a whole-result memory copy. The Direct Wasm packet module remained byte-identical across the two revisions.

**The runtime result is mixed.** Medium expressions took 4.639 ms on the first baseline call and 4.844 ms on the first candidate call (+4.4%). The candidate was slower in 9 of 15 rounds, with a median within-round difference of +0.159 ms. The large expression medians fell 3.5% on the first call and 4.7% on the fourth, but the distributions overlapped. The first-call candidate range reached 33.993 ms. Clang’s large expression medians also fell about 5% with identical executable sections. The measurements establish reduced storage and code size. They leave the size and direction of a runtime benefit uncertain.

The baseline was `a7bfcfa`, the candidate `d91e52b`. Measurements ran on 4 December 2026 from 11:00:36 to 11:01:01 UTC on an Intel Core i9-9980HK, x86-64 Linux 7.2.4-arch1-2, glibc 2.44, Python 3.14.0, Node 25.1.0 and Clang 22.1.8. The project suspended other builds, tests and profiling. Other machine workloads, scheduling, V8 tiering and filesystem caches were uncontrolled. All ranges include every observation. [Raw samples, flags, source and module hashes](results/error-results-2026-12-04.json)

## Guest execution

Times are **median (minimum–maximum) in milliseconds**. Medium expressions used 36,160 bytes, large expressions 577,947 bytes and large packets 1,084,120 bytes. Each first-call sample used a new Node process and one fresh instance. Each fourth-call sample started another fresh process, checked three warmups on the same instance, then measured the fourth guest call. The same driver reset the host input and output between calls and checked every result. Guest time includes synchronous host I/O. The archived warmed process wall time includes all four calls.

Each input, backend and revision received 15 first-call and 10 fourth-call samples. Jobs ran sequentially in shuffled rounds. The medium comparison uses the preceding scalar-local candidate as its baseline. Its percentages and the earlier focused repeat describe different changes. [Preceding medium-expression repeat](SCALAR-LOCALS.md#focused-repeat-of-medium-expressions)

| Input / backend | Baseline first call | Candidate first call | Baseline fourth call | Candidate fourth call |
| --- | --- | --- | --- | --- |
| Expressions, medium / direct | 4.639 (4.075–5.612) | 4.844 (3.993–7.781) | 0.945 (0.894–1.265) | 0.918 (0.730–1.072) |
| Expressions, medium / clang | 0.727 (0.665–1.031) | 0.735 (0.699–2.014) | 0.478 (0.419–0.664) | 0.515 (0.442–1.077) |
| Expressions, large / direct | 18.658 (16.014–21.308) | 18.003 (16.349–33.993) | 11.213 (10.204–12.566) | 10.688 (9.353–11.965) |
| Expressions, large / clang | 5.670 (5.062–7.607) | 5.404 (5.142–8.873) | 3.195 (2.727–3.481) | 3.019 (2.533–3.537) |
| Packets, large / direct | 20.338 (18.720–29.824) | 20.373 (18.793–26.634) | 4.290 (3.833–6.280) | 4.394 (4.011–5.761) |
| Packets, large / clang | 12.808 (12.036–15.528) | 12.569 (11.911–17.167) | 4.529 (4.166–6.027) | 4.462 (4.189–5.945) |

## Node module compilation

These are fresh-process `new WebAssembly.Module` times, measured separately from guest execution and Unified compilation, using `--no-wasm-lazy-compilation`. Observations are pooled by exact module SHA-256 across inputs and revisions. The identical packet direct module compiled in 0.298–4.137 ms. Both Clang workload pairs matched in all standard sections and differed only in custom sections.

| Workload | Revision / backend | Module SHA-256 prefix | Bytes | Compiles | Node module compile |
| --- | --- | --- | --- | --- | --- |
| Expressions | baseline/clang-wasm | `9476d2573cf7` | 26,743 | 30 | 0.340 (0.214–3.500) |
| Expressions | candidate/clang-wasm | `3adc2f132b72` | 26,743 | 30 | 0.309 (0.222–4.191) |
| Expressions | baseline/direct-wasm | `fb6fbc987bed` | 7,329 | 30 | 3.610 (0.566–4.015) |
| Expressions | candidate/direct-wasm | `73791d11515c` | 6,927 | 30 | 3.620 (0.525–4.337) |
| Packets | baseline/clang-wasm | `556c6a70d9f0` | 20,013 | 15 | 0.269 (0.239–0.806) |
| Packets | candidate/clang-wasm | `c52ac3ba30f2` | 20,013 | 15 | 0.273 (0.234–0.662) |
| Packets | both/direct-wasm | `133f53acefdf` | 3,976 | 30 | 0.563 (0.298–4.137) |

## Unified compiler costs

Five samples per operation and revision. Frontend time ends at typed IR. In-memory emission starts from pre-lowered IR. The artifact API independently starts from that IR and includes binary generation and metadata writes. Full direct CLI time includes startup, frontend, emission and output files. Compiler sampling followed the guest runs. For expressions, in-memory emission moved from 8.195 to 7.972 ms and full CLI time from 103.470 to 103.085 ms.

| Operation | Workload | Baseline | Candidate |
| --- | --- | --- | --- |
| Typed frontend | Expressions | 13.485 (13.081–13.789) | 13.444 (12.880–13.592) |
| Typed frontend | Packets | 5.915 (5.649–6.183) | 6.294 (5.777–7.274) |
| In-memory direct emission | Expressions | 8.195 (8.033–8.486) | 7.972 (7.738–8.044) |
| In-memory direct emission | Packets | 4.537 (4.309–4.971) | 4.749 (4.468–6.248) |
| Direct artifact API | Expressions | 11.187 (10.763–11.557) | 10.982 (9.636–11.211) |
| Direct artifact API | Packets | 5.086 (4.778–5.443) | 5.348 (4.960–5.603) |
| Full direct build CLI | Expressions | 103.470 (100.798–107.995) | 103.085 (97.948–114.084) |
| Full direct build CLI | Packets | 89.732 (83.917–95.752) | 93.446 (84.465–105.452) |

## Correctness and reproduction

Private error-result functions keep their hidden output pointer and public exports retain their scalar ABI. The optimization handles direct scalar or void success and explicit `fail(message)` for eligible return types. Evaluation and capture precede result initialization and deferred cleanup. Forwarded, propagated, nested, aggregate and owning error results retain their existing construction or transfer paths.

The independent behavioral cases passed on the frozen baseline. The candidate passed all six new regressions, including a structural check that detects the baseline copy. Combined error, ABI and ownership tests passed 36/36. The sanitizer-enabled full gate passed 586/586 in 160.76 seconds, including the 193-test unit gate, 44 sanitizer cases and 320 direct/Clang comparisons over 71 supported fixtures. All 104 benchmark preflight comparisons, 300 sampled calls and 360 warmups matched their oracles.

With the previous scalar-local candidate modules under `outputs/scalar-locals/candidate/`, this comparison ran `benchmark_error_results.py prepare`. The tool is no longer in the repository, because it builds a baseline from before the current command line. It is in the history, for example in commit `78d6b11`. Preparation verifies their archived hashes, reproduces the baseline direct modules from the frozen source snapshot and builds the candidate separately under `outputs/error-results/`. `benchmark_error_results.py measure` ran in a project quiet window. The harness verifies input, module, compiler and driver hashes before and after timing.
