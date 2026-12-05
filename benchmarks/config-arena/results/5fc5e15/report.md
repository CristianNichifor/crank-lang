# Arena configuration parser benchmark

Experimental local measurements; all variants implement the same byte grammar, own decoded fields, and use a chained hash index with parser-owned storage in a 64 MiB bump arena.

Native timings include process startup, stdin/stdout and cleanup. Wasm guest timings exclude Node startup, module compilation and instantiation. These columns are not directly comparable.

| Variant | Artifact bytes | Full build ms, median [min–max] |
| --- | ---: | ---: |
| unified-native | 200720 | 2072.246 [2008.668–2095.952] |
| direct-wasm | 57163 | 398.206 [381.166–400.141] |
| clang-wasm | 197665 | 2043.143 [2003.550–2207.919] |
| c | 51632 | 453.745 [443.224–477.707] |
| rust | 4563080 | 608.665 [585.118–648.875] |
| go | 2417657 | 47.709 [46.173–54.109] |
| zig | 4052096 | 19152.418 [18967.163–19182.178] |

| Input | Variant | Mode | Process ms | Guest ms | Module compile ms | Instantiate ms |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| small | unified-native | process | 0.813 [0.675–1.446] | — | — | — |
| small | direct-wasm | first | 61.146 [59.495–66.066] | 1.283 [1.134–1.401] | 4.496 [4.393–4.636] | 0.316 [0.297–0.556] |
| small | direct-wasm | fourth | 60.580 [59.167–69.056] | 0.600 [0.513–0.662] | 4.403 [4.334–4.591] | 0.285 [0.249–0.342] |
| small | clang-wasm | first | 62.508 [56.089–73.099] | 0.765 [0.613–0.853] | 3.852 [1.265–4.282] | 0.281 [0.185–0.633] |
| small | clang-wasm | fourth | 55.416 [50.854–65.718] | 0.145 [0.140–0.194] | 1.449 [1.364–3.764] | 0.301 [0.233–0.372] |
| small | c | process | 0.779 [0.636–0.938] | — | — | — |
| small | rust | process | 0.905 [0.703–2.133] | — | — | — |
| small | go | process | 1.860 [1.530–2.799] | — | — | — |
| small | zig | process | 0.682 [0.636–0.776] | — | — | — |
| medium | unified-native | process | 1.257 [1.115–1.432] | — | — | — |
| medium | direct-wasm | first | 71.053 [65.159–74.225] | 5.693 [5.336–7.361] | 4.514 [1.205–5.023] | 0.348 [0.244–0.536] |
| medium | direct-wasm | fourth | 78.011 [72.291–87.604] | 1.827 [1.542–2.331] | 4.417 [4.256–4.741] | 0.295 [0.222–0.375] |
| medium | clang-wasm | first | 76.956 [69.033–94.239] | 1.791 [1.646–2.198] | 1.436 [1.313–1.567] | 0.227 [0.207–0.284] |
| medium | clang-wasm | fourth | 77.190 [73.477–104.089] | 0.963 [0.922–1.187] | 1.520 [1.399–3.766] | 0.284 [0.234–0.410] |
| medium | c | process | 1.001 [0.940–1.545] | — | — | — |
| medium | rust | process | 1.344 [1.010–2.724] | — | — | — |
| medium | go | process | 2.462 [2.221–3.380] | — | — | — |
| medium | zig | process | 1.120 [0.944–1.589] | — | — | — |
| large | unified-native | process | 3.985 [3.552–9.058] | — | — | — |
| large | direct-wasm | first | 86.507 [81.186–94.439] | 25.797 [23.146–28.990] | 4.607 [4.317–4.885] | 0.333 [0.251–0.716] |
| large | direct-wasm | fourth | 108.057 [103.625–119.540] | 6.336 [5.752–6.866] | 4.374 [1.131–4.439] | 0.270 [0.224–0.306] |
| large | clang-wasm | first | 75.453 [63.091–87.683] | 9.466 [8.171–10.497] | 1.432 [1.219–1.571] | 0.242 [0.189–0.281] |
| large | clang-wasm | fourth | 84.619 [76.760–95.605] | 3.804 [3.188–6.673] | 1.434 [1.193–3.722] | 0.252 [0.210–0.313] |
| large | c | process | 3.512 [3.062–3.954] | — | — | — |
| large | rust | process | 3.979 [3.243–4.689] | — | — | — |
| large | go | process | 5.127 [4.782–5.767] | — | — | — |
| large | zig | process | 3.947 [3.121–6.381] | — | — | — |

| Variant | Large-input whole-process peak RSS (Linux KiB) |
| --- | ---: |
| unified-native | 3328 |
| direct-wasm | 64456 |
| clang-wasm | 65400 |
| c | 2956 |
| rust | 3436 |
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
