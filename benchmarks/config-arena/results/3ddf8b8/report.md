# Arena configuration parser benchmark

Experimental local measurements; all variants implement the same byte grammar, own decoded fields, and use a chained hash index with parser-owned storage in a 64 MiB bump arena.

Native timings include process startup, stdin/stdout and cleanup. Wasm guest timings exclude Node startup, module compilation and instantiation. These columns are not directly comparable.

| Variant | Artifact bytes | Build invocation ms, median [min–max] |
| --- | ---: | ---: |
| unified-native | 218512 | 553.456 [515.652–626.971] |
| direct-wasm | 57737 | 468.581 [433.124–590.467] |
| clang-wasm | 190563 | 2172.098 [2033.205–2456.745] |
| c | 51472 | 504.012 [456.479–558.746] |
| rust | 4563048 | 783.607 [701.226–921.172] |
| go | 2417657 | 72.059 [46.292–126.434] |
| zig | 4052016 | 20801.350 [19107.746–22820.118] |

Unified native repeated-build samples use warm incremental compilation and relinking, not cold/full recompilation. Cache receipts are read outside the timer.

| Native rebuild round | Object hits | Object misses |
| --- | ---: | ---: |
| 1 | 8 | 0 |
| 2 | 8 | 0 |
| 3 | 8 | 0 |
| 4 | 8 | 0 |
| 5 | 8 | 0 |

| Input | Variant | Mode | Process ms | Guest ms | Module compile ms | Instantiate ms |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| small | unified-native | process | 0.995 [0.933–1.719] | — | — | — |
| small | direct-wasm | first | 61.383 [60.348–70.377] | 1.322 [1.244–1.918] | 4.455 [4.313–4.640] | 0.269 [0.249–0.332] |
| small | direct-wasm | fourth | 72.123 [63.889–80.150] | 0.735 [0.546–1.020] | 4.717 [4.559–4.877] | 0.344 [0.305–0.645] |
| small | clang-wasm | first | 60.379 [54.728–66.391] | 0.808 [0.715–1.574] | 1.618 [1.358–3.786] | 0.250 [0.222–0.878] |
| small | clang-wasm | fourth | 63.198 [54.070–74.050] | 0.159 [0.145–0.175] | 1.501 [1.369–3.664] | 0.235 [0.212–0.298] |
| small | c | process | 0.782 [0.680–0.809] | — | — | — |
| small | rust | process | 0.992 [0.941–1.227] | — | — | — |
| small | go | process | 2.002 [1.820–2.437] | — | — | — |
| small | zig | process | 0.695 [0.584–0.800] | — | — | — |
| medium | unified-native | process | 1.424 [1.085–1.649] | — | — | — |
| medium | direct-wasm | first | 75.085 [65.540–82.865] | 6.333 [5.406–7.490] | 4.240 [1.294–4.465] | 0.279 [0.216–0.338] |
| medium | direct-wasm | fourth | 94.350 [73.340–109.625] | 2.212 [1.659–3.348] | 4.587 [4.252–5.059] | 0.392 [0.292–0.550] |
| medium | clang-wasm | first | 83.725 [80.458–107.564] | 2.010 [1.953–2.195] | 3.656 [1.553–3.874] | 0.287 [0.249–0.314] |
| medium | clang-wasm | fourth | 83.802 [73.102–99.248] | 1.050 [0.936–1.064] | 3.603 [1.459–3.691] | 0.238 [0.203–0.268] |
| medium | c | process | 1.023 [0.956–1.387] | — | — | — |
| medium | rust | process | 1.238 [1.162–1.511] | — | — | — |
| medium | go | process | 2.318 [1.911–2.355] | — | — | — |
| medium | zig | process | 1.147 [0.963–1.564] | — | — | — |
| large | unified-native | process | 4.899 [3.610–5.345] | — | — | — |
| large | direct-wasm | first | 85.519 [81.017–102.060] | 28.344 [21.513–29.230] | 4.406 [4.388–4.828] | 0.277 [0.233–0.454] |
| large | direct-wasm | fourth | 118.920 [111.815–126.470] | 6.911 [6.033–7.242] | 4.595 [4.346–4.776] | 0.296 [0.278–0.337] |
| large | clang-wasm | first | 84.603 [78.657–90.960] | 11.163 [9.755–13.097] | 1.589 [1.518–2.143] | 0.271 [0.219–0.410] |
| large | clang-wasm | fourth | 96.240 [85.051–127.577] | 3.721 [3.491–5.718] | 1.605 [1.463–4.626] | 0.281 [0.252–0.761] |
| large | c | process | 4.127 [3.093–5.139] | — | — | — |
| large | rust | process | 4.020 [3.808–5.744] | — | — | — |
| large | go | process | 5.689 [4.404–7.099] | — | — | — |
| large | zig | process | 3.970 [3.575–4.252] | — | — | — |

| Variant | Large-input whole-process peak RSS (Linux KiB) |
| --- | ---: |
| unified-native | 3360 |
| direct-wasm | 65292 |
| clang-wasm | 65792 |
| c | 2956 |
| rust | 3488 |
| go | 4196 |
| zig | 1920 |

Wasm uses default growable memory, not a fixed-page budget:

| Variant | Initial pages (64 KiB) | Declared maximum pages |
| --- | ---: | ---: |
| direct-wasm | 2 | not declared |
| clang-wasm | 2 | not declared |

## Method and limitations

- 5 seeded randomized rounds; independent build and execution orders. Every result checked against an independent oracle; fourth-call samples have three checked warmups on a fresh instance.
- Warm, unmanaged OS/toolchain caches. Build invocation includes source checking/emission and linking. Unified native may reuse validated module objects; Go/Zig may reuse compiler work. Cold compilation requires a separate experiment.
- Project-only quiet window, no machine-wide isolation. Range is observed min–max, not a confidence interval. No causal V8 tiering or universal speedup claim.
- Parser arenas charge a 16-byte header plus 16-byte-rounded payload for every carve, including zero-capacity descriptors. Old growth slabs and composite temporaries remain charged until the arena is destroyed. Input and host I/O allocations remain outside the parser arena.
- Chained duplicate indexes use the same fixed byte hash and composite keys. Crafted collisions can still cause quadratic behavior; there is no worst-case or security guarantee. Unicode validator implementations and allocator/runtime behavior differ; Go includes GC. No equal-OOM or equal-peak-memory guarantee across language runtimes.
- Artifact sizes are as-built, unstripped and include differing debug metadata/runtime payloads. Clang Wasm and native Unified retain default debug settings; see exact commands.
- RSS is a mandatory separate single large-input, first-call/process observation from Linux wait4 of the exact target child, in KiB. It includes the whole process, Node runtime and Go GC; it is not live parser heap usage and is outside timed samples.
- Fourth-mode process wall includes all four calls; guest_ms times only the fourth. Native process wall and Wasm first/fourth guest time are distinct metrics. Fourth-call timing may include tiering and allocator reuse; it is not guaranteed steady state.

Exact commands, tool versions, source/artifact/input hashes, all samples and separate RSS observations are in raw.json.
