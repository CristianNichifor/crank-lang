# Arena configuration parser benchmark

Experimental local measurements; all variants implement the same byte grammar, own decoded fields, and use a chained hash index with parser-owned storage in a 64 MiB bump arena.

Native timings include process startup, stdin/stdout and cleanup. Wasm guest timings exclude Node startup, module compilation and instantiation. These columns are not directly comparable.

| Variant | Artifact bytes | Full build ms, median [min–max] |
| --- | ---: | ---: |
| unified-native | 204512 | 2183.340 [1819.542–2248.948] |
| direct-wasm | 57524 | 369.971 [334.279–414.192] |
| clang-wasm | 199021 | 2102.973 [1756.901–2268.902] |
| c | 51472 | 446.836 [401.241–1266.841] |
| rust | 4563048 | 669.573 [530.724–1183.473] |
| go | 2417657 | 46.423 [40.109–413.366] |
| zig | 4052016 | 18848.881 [17911.429–20330.877] |

| Input | Variant | Mode | Process ms | Guest ms | Module compile ms | Instantiate ms |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| small | unified-native | process | 0.803 [0.752–1.364] | — | — | — |
| small | direct-wasm | first | 60.557 [59.581–70.499] | 1.263 [1.181–2.203] | 4.390 [4.135–4.601] | 0.267 [0.219–0.277] |
| small | direct-wasm | fourth | 62.287 [56.698–69.426] | 0.687 [0.598–0.742] | 4.382 [4.304–4.662] | 0.272 [0.220–0.356] |
| small | clang-wasm | first | 61.006 [54.735–64.424] | 0.984 [0.757–1.082] | 1.542 [1.394–2.077] | 0.285 [0.230–0.427] |
| small | clang-wasm | fourth | 55.784 [52.476–63.646] | 0.154 [0.137–0.191] | 1.349 [1.167–2.052] | 0.229 [0.194–0.383] |
| small | c | process | 0.830 [0.651–1.053] | — | — | — |
| small | rust | process | 1.025 [0.863–1.975] | — | — | — |
| small | go | process | 1.789 [1.583–1.983] | — | — | — |
| small | zig | process | 0.954 [0.716–1.106] | — | — | — |
| medium | unified-native | process | 1.218 [1.118–1.368] | — | — | — |
| medium | direct-wasm | first | 80.451 [62.751–88.891] | 5.981 [5.493–8.160] | 4.394 [1.190–4.845] | 0.282 [0.226–0.460] |
| medium | direct-wasm | fourth | 85.964 [68.206–106.624] | 1.908 [1.666–3.268] | 4.503 [4.263–5.292] | 0.294 [0.231–0.413] |
| medium | clang-wasm | first | 72.372 [67.791–82.487] | 1.790 [1.712–2.013] | 1.586 [1.328–3.951] | 0.289 [0.217–0.486] |
| medium | clang-wasm | fourth | 80.436 [69.141–86.108] | 0.897 [0.835–1.160] | 3.606 [1.255–4.175] | 0.259 [0.201–0.328] |
| medium | c | process | 1.122 [0.976–1.561] | — | — | — |
| medium | rust | process | 1.329 [1.272–2.554] | — | — | — |
| medium | go | process | 2.276 [2.001–2.973] | — | — | — |
| medium | zig | process | 1.049 [0.958–1.172] | — | — | — |
| large | unified-native | process | 4.177 [4.030–4.527] | — | — | — |
| large | direct-wasm | first | 89.241 [80.942–99.245] | 26.475 [21.299–30.544] | 4.500 [4.299–5.575] | 0.266 [0.219–0.330] |
| large | direct-wasm | fourth | 103.610 [99.189–118.777] | 6.398 [6.241–7.106] | 4.422 [4.305–5.069] | 0.293 [0.220–0.508] |
| large | clang-wasm | first | 79.581 [69.686–85.252] | 9.058 [8.245–10.586] | 1.586 [1.347–3.689] | 0.292 [0.217–0.349] |
| large | clang-wasm | fourth | 94.087 [92.436–128.273] | 3.826 [3.433–8.096] | 1.612 [1.434–3.652] | 0.258 [0.214–0.974] |
| large | c | process | 3.223 [3.008–3.905] | — | — | — |
| large | rust | process | 3.777 [3.624–4.892] | — | — | — |
| large | go | process | 4.786 [4.572–4.965] | — | — | — |
| large | zig | process | 3.589 [3.355–3.830] | — | — | — |

| Variant | Large-input whole-process peak RSS (Linux KiB) |
| --- | ---: |
| unified-native | 3336 |
| direct-wasm | 64832 |
| clang-wasm | 65852 |
| c | 2956 |
| rust | 3520 |
| go | 4196 |
| zig | 2048 |

Wasm uses default growable memory, not a fixed-page budget:

| Variant | Initial pages (64 KiB) | Declared maximum pages |
| --- | ---: | ---: |
| direct-wasm | 2 | not declared |
| clang-wasm | 2 | not declared |

## Method and limitations

- 5 seeded randomized rounds; independent build and execution orders. Every result checked against an independent oracle; fourth-call samples have three checked warmups on a fresh instance.
- Warm, unmanaged OS/toolchain caches. Full build means the complete command invocation, including artifact generation; cached Go/Zig builds may reuse compiler work.
- Project-only quiet window, no machine-wide isolation. Range is observed min–max, not a confidence interval. No causal V8 tiering or universal speedup claim.
- Parser arenas charge a 16-byte header plus 16-byte-rounded payload for every carve, including zero-capacity descriptors. Old growth slabs and composite temporaries remain charged until the arena is destroyed. Input and host I/O allocations remain outside the parser arena.
- Chained duplicate indexes use the same fixed byte hash and composite keys. Crafted collisions can still cause quadratic behavior; there is no worst-case or security guarantee. Unicode validator implementations and allocator/runtime behavior differ; Go includes GC. No equal-OOM or equal-peak-memory guarantee across language runtimes.
- Artifact sizes are as-built, unstripped and include differing debug metadata/runtime payloads. Clang Wasm and native Unified retain default debug settings; see exact commands.
- RSS is a mandatory separate single large-input, first-call/process observation from Linux wait4 of the exact target child, in KiB. It includes the whole process, Node runtime and Go GC; it is not live parser heap usage and is outside timed samples.
- Fourth-mode process wall includes all four calls; guest_ms times only the fourth. Native process wall and Wasm first/fourth guest time are distinct metrics. Fourth-call timing may include tiering and allocator reuse; it is not guaranteed steady state.

Exact commands, tool versions, source/artifact/input hashes, all samples and separate RSS observations are in raw.json.
