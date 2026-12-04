# Configuration parser benchmark

Experimental local measurements; all variants implement the same byte grammar, own decoded fields, and scan prior entries for duplicates.

Native timings include process startup, stdin/stdout and cleanup. Wasm guest timings exclude Node startup, module compilation and instantiation. These columns are not directly comparable.

| Variant | Artifact bytes | Full build ms, median [min–max] |
| --- | ---: | ---: |
| unified-native | 107552 | 868.315 [828.044–988.946] |
| direct-wasm | 34024 | 221.770 [172.149–267.847] |
| clang-wasm | 98744 | 1238.525 [1006.244–1379.345] |
| c | 36496 | 203.918 [178.983–248.474] |
| rust | 4550648 | 354.847 [283.097–434.013] |
| go | 2387996 | 40.733 [39.424–45.501] |
| zig | 4027640 | 19404.846 [14724.991–20277.370] |

| Input | Variant | Mode | Process ms | Guest ms | Module compile ms | Instantiate ms |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| small | unified-native | process | 0.914 [0.636–2.439] | — | — | — |
| small | direct-wasm | first | 66.012 [46.306–72.029] | 0.795 [0.680–0.906] | 4.127 [4.078–4.306] | 0.342 [0.188–0.562] |
| small | direct-wasm | fourth | 65.252 [52.662–67.648] | 0.436 [0.368–0.529] | 4.112 [3.941–4.463] | 0.279 [0.179–0.763] |
| small | clang-wasm | first | 45.655 [44.912–59.786] | 0.406 [0.365–0.745] | 0.782 [0.671–1.017] | 0.265 [0.178–0.343] |
| small | clang-wasm | fourth | 69.999 [52.317–78.910] | 0.137 [0.122–0.227] | 0.889 [0.675–3.857] | 0.264 [0.186–0.708] |
| small | c | process | 0.733 [0.664–0.887] | — | — | — |
| small | rust | process | 0.958 [0.868–1.749] | — | — | — |
| small | go | process | 1.453 [1.275–1.608] | — | — | — |
| small | zig | process | 0.748 [0.512–0.794] | — | — | — |
| medium | unified-native | process | 1.253 [1.107–1.720] | — | — | — |
| medium | direct-wasm | first | 62.988 [52.129–76.838] | 4.282 [4.092–5.510] | 4.198 [4.114–4.416] | 0.201 [0.185–0.808] |
| medium | direct-wasm | fourth | 73.531 [60.005–91.056] | 1.549 [1.337–1.996] | 4.121 [3.986–4.190] | 0.263 [0.193–0.374] |
| medium | clang-wasm | first | 60.585 [49.639–67.193] | 3.099 [2.591–3.485] | 0.712 [0.654–0.981] | 0.210 [0.178–0.598] |
| medium | clang-wasm | fourth | 63.793 [57.044–94.232] | 2.679 [2.439–2.886] | 3.444 [0.715–3.706] | 0.294 [0.182–0.312] |
| medium | c | process | 1.088 [0.949–1.701] | — | — | — |
| medium | rust | process | 1.323 [1.184–2.747] | — | — | — |
| medium | go | process | 1.981 [1.666–2.355] | — | — | — |
| medium | zig | process | 1.316 [1.099–2.827] | — | — | — |
| large | unified-native | process | 16.949 [14.804–21.745] | — | — | — |
| large | direct-wasm | first | 110.923 [98.655–136.065] | 53.849 [48.502–65.982] | 4.239 [3.967–4.372] | 0.477 [0.185–0.790] |
| large | direct-wasm | fourth | 233.180 [191.565–242.058] | 34.817 [29.119–38.433] | 4.012 [3.947–4.209] | 0.229 [0.192–0.291] |
| large | clang-wasm | first | 167.785 [146.346–288.876] | 113.950 [101.383–194.412] | 0.693 [0.630–1.658] | 0.206 [0.184–0.538] |
| large | clang-wasm | fourth | 370.461 [342.432–433.949] | 66.749 [63.994–77.386] | 0.757 [0.670–0.881] | 0.228 [0.225–0.280] |
| large | c | process | 9.126 [8.309–9.604] | — | — | — |
| large | rust | process | 10.126 [9.081–11.544] | — | — | — |
| large | go | process | 10.859 [9.633–18.700] | — | — | — |
| large | zig | process | 15.660 [14.062–17.589] | — | — | — |

Peak RSS was not collected: `/usr/bin/time` was unavailable. No memory-footprint comparison is established.

## Method and limitations

- 5 seeded randomized rounds; independent build and execution orders. Every result checked against an independent oracle; fourth-call samples have three checked warmups on a fresh instance.
- Warm, unmanaged OS/toolchain caches. Full build means the complete command invocation, including artifact generation; cached Go/Zig builds may reuse compiler work.
- Project-only quiet window, no machine-wide isolation. Range is observed min–max, not a confidence interval. No causal V8 tiering or universal speedup claim.
- Linear duplicate detection is quadratic in entry count for every port. Unicode validator implementations and allocator/runtime behavior differ; Go includes GC. No equal-OOM or equal-peak-memory guarantee across language runtimes.
- Artifact sizes are as-built, unstripped and include differing debug metadata/runtime payloads. Clang Wasm and native Unified retain default debug settings; see exact commands.
- When available, RSS is a separate single process peak observation in KiB, includes runtime/Node and is not live parser heap usage. RSS runs are outside timed samples.
- Fourth-mode process wall includes all four calls; guest_ms times only the fourth. Native process wall and Wasm first/fourth guest time are distinct metrics. Fourth-call timing may include tiering and allocator reuse; it is not guaranteed steady state.

Exact commands, tool versions, source/artifact/input hashes, all samples and separate RSS observations are in raw.json.
