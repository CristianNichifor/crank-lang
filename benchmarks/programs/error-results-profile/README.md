# Direct Wasm scalar error returns

On the large expressions fixture, constructing scalar error results in the caller's result slot eliminated **512,415 copies of 32 bytes**. The successful path through `checked` accounts for 446,877 of them. The packets module was byte-identical across revisions. This exploratory profile measures emitted operations and samples their execution. It provides no controlled latency or throughput estimate.

| Large input, one invocation | Expressions at a7bfcfa | Expressions at d91e52b | Packets, both |
| --- | ---: | ---: | ---: |
| Input bytes | 577,947 | 577,947 | 1,084,120 |
| Module bytes | 7,329 | 6,927 | 3,976 |
| Executed guest call instructions | 10,626,327 | 10,626,327 | 6,676,821 |
| Executed memory.copy instructions | 1,446,315 | 933,900 | 8,212 |
| Requested copy bytes | 32,384,016 | 15,986,736 | 2,224,464 |
| Executed memory.fill instructions | 512,424 | 512,424 | 16 |
| Requested fill bytes | 16,397,473 | 16,397,473 | 401 |
| Host read / output callbacks | 10 / 4 | 10 / 4 | 11 / 20 |

The recursive `expression` function fell from 3,344 to 3,116 instruction bytes with 175 locals in both builds. It executed 65,536 fewer copies. The remaining two eliminated copies occurred in `evaluate_stdin` and `main`. On this input `checked` still executed 446,877 result fills, and `skip_space` copied 401,408 16-byte slice descriptors. The largest expression call edge was `space` calling byte equality 1,368,058 times. In packets, `summarize` called both the byte-to-u32 cast and u32 addition 2,160,048 times each. Input buffering accounted for 2,093,056 packet copy bytes across ten copies.

Starting from exported functions, direct call edges reach all 38 expression definitions and all 21 packet definitions, plus three imports in each module. This includes all 26 and 12 numeric helpers respectively, both allocator functions in each module, the I/O helpers and the entry wrappers. Every definition ran on its large fixture. The wrapper's guest inbound count is zero because JavaScript invokes it. Whole-function reachability leaves no unused definition to remove in either binary.

## V8 observations

Node 25.1.0 (V8 14.1.146.11-node.11) ran each original module in a fresh process per tier with `--no-wasm-lazy-compilation --trace-wasm-compilation-times` and either `--liftoff-only` or `--no-liftoff`. The Inspector requested a 200 µs interval over eight large invocations on the same instance. Inspector sampling can affect tiering. Forced tiers, inlining and leaf attribution also constrain comparisons with ordinary execution.

| V8 reported code bytes | Expressions at a7bfcfa | Expressions at d91e52b | Packets, both |
| --- | ---: | ---: | ---: |
| Liftoff | 27,504 | 25,460 | 14,324 |
| TurboFan | 52,712 | 49,328 | 17,008 |

The baseline expression parser itself received 863 of 2,477 Liftoff leaf samples and 230 of 585 TurboFan samples. Packet `summarize` received 278 of 840 baseline Liftoff samples, while `main` received 118 of 127 TurboFan samples. Inlining can shift attribution to callers. Compilation traces reported 7 ms for TurboFan's `expression` on both revisions and 0 ms for all Liftoff functions at the trace's integer-millisecond resolution. These traces cannot resolve a submillisecond module compilation estimate.

## Evidence and scope

[functions.csv](functions.csv) contains one row per revision, workload and Wasm function index, including imports. Body bytes include local declarations and the final end opcode. Instruction bytes exclude both. Local counts exclude parameters. Static site counts and V8 fields refer to the original module. Dynamic counts come from a separately instrumented copy on one large invocation. Requested bytes exclude ordinary loads, stores and host copies. V8 may inline emitted calls or optimize bulk operations. Callback counts alone cannot establish time spent in I/O.

[manifest.json](manifest.json) records the source revisions and SHA-256 hashes of the profiled sources, original and instrumented modules, and large inputs. Both original and counted modules matched the fixture oracle on all 15 expression and 11 packet cases for each revision. Raw site counts, traces and CPU profiles remain under `outputs/error-results/{a7bfcfa,scalar-sret}/{expressions,packets}/`. The collection scripts are `tools/profiling/profile_error_results.py` and `tools/profiling/profile_error_results.mjs`.
