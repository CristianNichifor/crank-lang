# Configuration parser benchmark

Experimental local measurements; all variants implement the same byte grammar, own decoded fields, and scan prior entries for duplicates.

Native timings include process startup, stdin/stdout and cleanup. Wasm guest timings exclude Node startup, module compilation and instantiation. These columns are not directly comparable.

| Variant | Artifact bytes | Full build ms, median [min–max] |
| --- | ---: | ---: |
| unified-native | 107472 | 1715.504 [1420.235–1799.045] |
| direct-wasm | 34419 | 370.783 [282.923–1127.778] |
| clang-wasm | 99480 | 2198.652 [1939.606–2837.204] |
| c | 36496 | 353.689 [301.912–422.033] |
| rust | 4550648 | 600.257 [426.907–718.141] |
| go | 2387996 | 93.843 [79.486–130.057] |
| zig | 4027632 | 30120.274 [27851.774–37539.144] |

| Input | Variant | Mode | Process ms | Guest ms | Module compile ms | Instantiate ms |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| small | unified-native | process | 1.226 [0.885–3.492] | — | — | — |
| small | direct-wasm | first | 85.794 [80.164–95.000] | 1.540 [1.032–1.892] | 4.481 [4.150–4.840] | 0.464 [0.363–0.517] |
| small | direct-wasm | fourth | 107.430 [79.256–118.680] | 1.106 [0.882–3.394] | 4.744 [4.415–5.988] | 0.499 [0.456–0.721] |
| small | clang-wasm | first | 73.506 [61.441–96.193] | 0.661 [0.568–0.943] | 1.582 [0.965–3.598] | 0.358 [0.311–0.425] |
| small | clang-wasm | fourth | 101.185 [80.778–132.587] | 0.285 [0.191–0.337] | 1.571 [1.105–3.493] | 0.342 [0.333–0.447] |
| small | c | process | 0.965 [0.750–1.199] | — | — | — |
| small | rust | process | 1.048 [0.988–1.711] | — | — | — |
| small | go | process | 1.987 [1.742–2.621] | — | — | — |
| small | zig | process | 0.985 [0.878–2.464] | — | — | — |
| medium | unified-native | process | 1.777 [1.518–2.928] | — | — | — |
| medium | direct-wasm | first | 96.883 [85.461–120.884] | 9.699 [6.556–11.393] | 4.451 [3.973–4.800] | 0.492 [0.281–0.818] |
| medium | direct-wasm | fourth | 128.143 [95.684–132.108] | 3.365 [2.002–4.070] | 4.301 [1.953–4.523] | 0.472 [0.339–0.608] |
| medium | clang-wasm | first | 96.871 [78.569–109.756] | 6.828 [5.666–7.904] | 1.087 [1.002–1.492] | 0.343 [0.289–0.544] |
| medium | clang-wasm | fourth | 101.054 [82.126–112.715] | 4.695 [2.252–6.930] | 1.144 [0.921–1.547] | 0.343 [0.278–0.550] |
| medium | c | process | 1.448 [1.328–2.049] | — | — | — |
| medium | rust | process | 1.683 [1.389–2.746] | — | — | — |
| medium | go | process | 2.733 [2.306–3.865] | — | — | — |
| medium | zig | process | 1.820 [1.598–3.538] | — | — | — |
| large | unified-native | process | 17.470 [13.015–20.560] | — | — | — |
| large | direct-wasm | first | 223.519 [191.790–249.868] | 120.874 [106.940–141.623] | 4.818 [4.028–5.662] | 0.523 [0.517–1.161] |
| large | direct-wasm | fourth | 316.813 [302.337–414.448] | 48.669 [42.368–53.648] | 4.532 [4.265–4.712] | 0.425 [0.296–0.529] |
| large | clang-wasm | first | 293.834 [261.868–459.833] | 203.129 [184.746–314.356] | 1.462 [1.124–3.598] | 0.373 [0.349–0.491] |
| large | clang-wasm | fourth | 584.254 [532.869–665.473] | 108.284 [89.963–113.024] | 1.576 [0.986–3.464] | 0.360 [0.331–0.524] |
| large | c | process | 14.707 [14.008–22.286] | — | — | — |
| large | rust | process | 14.673 [12.666–19.322] | — | — | — |
| large | go | process | 16.911 [14.479–26.413] | — | — | — |
| large | zig | process | 21.592 [19.766–37.855] | — | — | — |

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
