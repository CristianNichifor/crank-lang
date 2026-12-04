# Scalar-local promotion and executable-only native builds

On the large packet stream, promoting eligible scalar bindings to Wasm locals reduced median guest time from **22.423 to 20.270 ms** on the first call and from **5.759 to 4.167 ms** on the fourth call. The warmed packet samples had disjoint ranges. Large expressions showed a smaller shift, from **18.790 to 17.540 ms** fresh and **11.728 to 11.212 ms** warmed, with overlapping ranges and a 22.395 ms warmed candidate sample. The medium expression first-call median increased from 4.313 to 5.223 ms. These two workloads provide a reason to profile the expression evaluator before choosing another emitter optimization.

For native release builds, selecting only the executable reduced median full command time from **552.011 to 324.894 ms** for expressions and **382.972 to 264.866 ms** for packets. Both command variants emit C and metadata and link the program. The default also links a shared library.

Baseline compiler `8dd1293`, candidate `45909fc` (including native selection `1aa286f`). Measured 4 December 2026, 10:30:40–10:31:18 UTC, on an Intel Core i9-9980HK, x86-64 Linux 7.2.4-arch1-2, glibc 2.44, Python 3.14.0, Node 25.1.0 and Clang 22.1.8. The project suspended competing builds and tests. Other machine workloads, CPU scheduling, filesystem caches and V8 tiering could affect the distributions. All tables show **median (minimum–maximum) in milliseconds**, except sizes in bytes. [Raw samples, flags and hashes](results/scalar-locals-2026-12-04.json) · [Reproduction and methodology](README.md#paired-scalar-local-benchmark)

## Runtime

Both revisions consumed identical stdin bytes. Small, medium and large expressions used 559, 36,160 and 577,947 bytes. Packet inputs used 1,510, 68,363 and 1,084,120 bytes. Each fresh sample timed the first call on a new Node process and instance. Each warmed sample used a separate fresh process and measured its fourth call after three checked warmups on the same instance, resetting input and output between calls. Guest time includes synchronous host I/O. Medium uses five samples per cell. Large uses 15 fresh and 10 warmed samples per module.

| Workload / size | Wasm | Baseline first call | Candidate first call | Baseline fourth call | Candidate fourth call |
| --- | --- | --- | --- | --- | --- |
| Expressions / medium | Direct | 4.313 (4.070–4.698) | 5.223 (4.278–6.513) | 0.963 (0.831–1.077) | 0.867 (0.822–1.003) |
| Expressions / medium | Clang | 0.763 (0.693–0.832) | 0.725 (0.681–0.844) | 0.482 (0.417–0.538) | 0.508 (0.448–0.516) |
| Expressions / large | Direct | 18.790 (16.715–21.916) | 17.540 (16.425–19.137) | 11.728 (10.217–12.348) | 11.212 (9.785–22.395) |
| Expressions / large | Clang | 5.363 (4.857–6.717) | 5.455 (4.916–8.122) | 2.998 (2.686–3.558) | 2.882 (2.580–3.759) |
| Packets / medium | Direct | 2.363 (2.268–2.813) | 2.328 (2.066–2.705) | 0.404 (0.324–0.506) | 0.301 (0.289–0.317) |
| Packets / medium | Clang | 1.140 (1.038–2.864) | 1.194 (1.086–1.394) | 0.735 (0.718–0.927) | 0.717 (0.658–1.043) |
| Packets / large | Direct | 22.423 (19.741–24.266) | 20.270 (17.356–26.181) | 5.759 (5.110–6.077) | 4.167 (3.856–4.599) |
| Packets / large | Clang | 12.450 (11.421–16.236) | 12.944 (11.689–21.388) | 4.501 (4.303–5.397) | 4.350 (4.073–4.661) |

Full process wall time includes Node startup, module and input reads, compilation, instantiation, output collection and exit. On large expressions, fresh direct process medians were 70.888 and 70.616 ms for baseline and candidate. On large packets they were 76.430 and 72.730 ms. The raw `process_ms` for warmed samples additionally includes all three preliminary calls. The fourth-call columns above use only the last guest interval.

## Module sizes and Node compilation

Each row pools 25 fresh-process module compilations across all three input sizes, grouped by the exact SHA-256 of the bytes passed to Node with `--no-wasm-lazy-compilation`. Input arrives before the compile timer starts. Identical candidate packet bytes compiled in 0.318–4.006 ms, illustrating the spread even for one fixed module. The Clang revisions have identical standard Wasm sections for each workload. Only custom sections differ.

| Workload | Wasm | Revision | Bytes | SHA-256 prefix | Node module compile |
| --- | --- | --- | --- | --- | --- |
| Expressions | Direct | baseline | 7,775 | `1af6bb91747a` | 3.779 (3.437–4.082) |
| Expressions | Direct | candidate | 7,329 | `fb6fbc987bed` | 3.806 (0.566–4.228) |
| Expressions | Clang | baseline | 26,733 | `a253bf65b53a` | 0.323 (0.276–0.636) |
| Expressions | Clang | candidate | 26,743 | `9476d2573cf7` | 0.319 (0.260–3.397) |
| Packets | Direct | baseline | 4,310 | `01e5d168df92` | 0.409 (0.291–3.986) |
| Packets | Direct | candidate | 3,976 | `133f53acefdf` | 0.452 (0.318–4.006) |
| Packets | Clang | baseline | 20,003 | `5379568c9d0b` | 0.251 (0.215–0.853) |
| Packets | Clang | candidate | 20,013 | `556c6a70d9f0` | 0.263 (0.233–0.547) |

## Compiler phases and full commands

Five samples per operation, interleaved by round. The frontend measurement ends at typed IR. The emission measurement starts with that IR in memory. The artifact API starts from the same IR and includes binary generation and metadata writes. Each full CLI measurement separately includes process startup and all normal outputs. All runs used the existing filesystem cache state.

| Operation | Revision | Expressions | Packets |
| --- | --- | --- | --- |
| Frontend to typed IR | baseline | 13.427 (13.171–15.032) | 6.200 (5.977–7.998) |
| Frontend to typed IR | candidate | 14.574 (12.958–16.631) | 5.974 (5.837–8.405) |
| Direct emit in memory | baseline | 8.814 (7.636–9.881) | 4.611 (4.379–5.708) |
| Direct emit in memory | candidate | 8.504 (7.778–8.772) | 4.541 (4.493–6.120) |
| Direct artifact API | baseline | 11.462 (10.535–12.389) | 5.297 (4.590–6.215) |
| Direct artifact API | candidate | 13.520 (10.551–13.884) | 5.755 (4.653–5.842) |
| Direct Wasm full CLI | baseline | 116.986 (113.663–136.054) | 101.194 (91.489–119.210) |
| Direct Wasm full CLI | candidate | 113.711 (101.686–139.870) | 105.208 (101.604–126.436) |
| Clang Wasm release full CLI | candidate | 317.283 (269.967–349.763) | 244.749 (227.474–297.820) |
| Native release full CLI, default | candidate | 552.011 (519.170–623.209) | 382.972 (368.115–420.008) |
| Native release full CLI, exe only | candidate | 324.894 (298.201–378.200) | 264.866 (240.810–301.453) |

The baseline source snapshot reproduced both archived direct modules byte-for-byte. The two revisions of each Wasm backend and both candidate executable-only programs passed all 130 preflight comparisons, including negative inputs. All 360 sampled guest calls and all 480 timed-run warmups matched the output and status oracle. Full conformance passed 586/586 cases, including 44 sanitizer cases and 320 direct/Clang comparisons across 71 supported fixtures. [Original foundation results](RESULTS.md)

## Focused repeat of medium expressions

The direct candidate again had a higher median first-call time. The increase was **5.9%** in this 15-round repeat, compared with **21.1%** in the original five samples. The direct candidate was slower in 9 of 15 rounds. The median of the within-round candidate-minus-baseline differences was +0.030 ms, and the sample ranges overlapped. This supports reporting a possible modest slowdown on this input. Its size varied between runs.

| Wasm | Baseline first call, ms | Candidate first call, ms | Change in median |
| --- | --- | --- | ---: |
| Direct | 4.065 (3.777–5.757) | 4.305 (3.807–4.759) | +5.9% |
| Clang | 0.680 (0.633–0.920) | 0.693 (0.643–0.766) | +1.9% |

Each round ran the four frozen modules once in shuffled order, each in a fresh Node process and instance. The module, driver, host adapter and 36,160-byte input hashes matched the original run. All 60 calls consumed the full input, returned status 0 and printed `2048 -2565930` followed by a newline. Other project builds and tests were idle on the shared machine. [Focused repeat raw samples, hashes and flags](results/scalar-locals-medium-expressions-repeat-2026-12-04.json)
