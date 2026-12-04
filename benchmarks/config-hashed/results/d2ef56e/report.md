# Hashed configuration parser benchmark

Experimental local measurements; all variants implement the same byte grammar, own decoded fields, and use a chained hash index for duplicate detection.

Native timings include process startup, stdin/stdout and cleanup. Wasm guest timings exclude Node startup, module compilation and instantiation. These columns are not directly comparable.

| Variant | Artifact bytes | Full build ms, median [min–max] |
| --- | ---: | ---: |
| unified-native | 153472 | 1636.995 [1532.106–1794.947] |
| direct-wasm | 54749 | 272.264 [256.493–310.644] |
| clang-wasm | 160989 | 2285.519 [2092.619–2529.629] |
| c | 41864 | 350.667 [301.593–379.289] |
| rust | 4557976 | 544.341 [481.916–746.529] |
| go | 2389992 | 55.508 [53.446–171.537] |
| zig | 4056648 | 19002.937 [18765.195–19372.715] |

| Input | Variant | Mode | Process ms | Guest ms | Module compile ms | Instantiate ms |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| small | unified-native | process | 0.804 [0.606–2.051] | — | — | — |
| small | direct-wasm | first | 63.291 [61.683–64.879] | 0.973 [0.932–1.359] | 4.549 [4.284–4.823] | 0.306 [0.238–0.789] |
| small | direct-wasm | fourth | 60.193 [58.355–71.505] | 0.633 [0.492–0.783] | 4.347 [1.125–4.507] | 0.224 [0.209–0.482] |
| small | clang-wasm | first | 50.786 [46.031–61.267] | 0.454 [0.430–0.765] | 1.060 [1.025–1.236] | 0.212 [0.203–0.463] |
| small | clang-wasm | fourth | 74.197 [71.165–88.164] | 0.189 [0.157–0.288] | 1.255 [1.047–1.814] | 0.304 [0.212–0.334] |
| small | c | process | 0.632 [0.573–0.758] | — | — | — |
| small | rust | process | 0.886 [0.793–1.058] | — | — | — |
| small | go | process | 1.770 [1.459–2.261] | — | — | — |
| small | zig | process | 0.696 [0.617–1.337] | — | — | — |
| medium | unified-native | process | 1.145 [1.015–1.262] | — | — | — |
| medium | direct-wasm | first | 74.567 [59.608–76.866] | 5.547 [5.037–6.413] | 4.375 [4.101–4.593] | 0.302 [0.211–0.699] |
| medium | direct-wasm | fourth | 81.226 [66.869–90.292] | 2.640 [2.278–2.790] | 4.231 [1.114–4.772] | 0.262 [0.206–0.327] |
| medium | clang-wasm | first | 72.579 [62.435–75.592] | 3.856 [3.595–4.175] | 1.040 [1.013–1.076] | 0.210 [0.204–0.225] |
| medium | clang-wasm | fourth | 79.861 [66.580–93.748] | 4.587 [3.674–4.839] | 1.083 [1.024–1.529] | 0.284 [0.213–0.640] |
| medium | c | process | 0.947 [0.836–1.206] | — | — | — |
| medium | rust | process | 1.162 [1.089–1.663] | — | — | — |
| medium | go | process | 1.916 [1.621–2.275] | — | — | — |
| medium | zig | process | 1.198 [1.104–1.509] | — | — | — |
| large | unified-native | process | 4.068 [3.939–4.407] | — | — | — |
| large | direct-wasm | first | 79.172 [75.486–92.976] | 25.246 [21.228–28.540] | 4.406 [4.216–4.622] | 0.296 [0.221–0.390] |
| large | direct-wasm | fourth | 184.578 [179.914–205.596] | 30.681 [28.807–31.229] | 4.292 [4.130–4.740] | 0.230 [0.218–0.646] |
| large | clang-wasm | first | 239.808 [229.369–285.127] | 187.568 [182.692–226.994] | 1.059 [1.028–1.120] | 0.227 [0.209–0.267] |
| large | clang-wasm | fourth | 809.727 [782.414–842.090] | 187.912 [170.269–191.823] | 1.136 [1.085–1.256] | 0.266 [0.227–0.283] |
| large | c | process | 3.505 [3.153–4.422] | — | — | — |
| large | rust | process | 3.926 [3.408–4.527] | — | — | — |
| large | go | process | 4.794 [3.940–5.448] | — | — | — |
| large | zig | process | 4.739 [4.206–5.630] | — | — | — |

Peak RSS was not collected: `/usr/bin/time` was unavailable. No memory-footprint comparison is established.

Wasm uses default growable memory, not a fixed-page budget:

| Variant | Initial pages (64 KiB) | Declared maximum pages |
| --- | ---: | ---: |
| direct-wasm | 2 | not declared |
| clang-wasm | 2 | not declared |

## Method and limitations

- 5 seeded randomized rounds; independent build and execution orders. Every result checked against an independent oracle; fourth-call samples have three checked warmups on a fresh instance.
- Warm, unmanaged OS/toolchain caches. Full build means the complete command invocation, including artifact generation; cached Go/Zig builds may reuse compiler work.
- Project-only quiet window, no machine-wide isolation. Range is observed min–max, not a confidence interval. No causal V8 tiering or universal speedup claim.
- Chained duplicate indexes use the same fixed byte hash and composite keys. Crafted collisions can still cause quadratic behavior; there is no worst-case or security guarantee. Unicode validator implementations and allocator/runtime behavior differ; Go includes GC. No equal-OOM or equal-peak-memory guarantee across language runtimes.
- Artifact sizes are as-built, unstripped and include differing debug metadata/runtime payloads. Clang Wasm and native Unified retain default debug settings; see exact commands.
- When available, RSS is a separate single process peak observation in KiB, includes runtime/Node and is not live parser heap usage. RSS runs are outside timed samples.
- Fourth-mode process wall includes all four calls; guest_ms times only the fourth. Native process wall and Wasm first/fourth guest time are distinct metrics. Fourth-call timing may include tiering and allocator reuse; it is not guaranteed steady state.

Exact commands, tool versions, source/artifact/input hashes, all samples and separate RSS observations are in raw.json.
