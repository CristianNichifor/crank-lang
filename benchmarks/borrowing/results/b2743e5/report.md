# Borrowed access and explicit copy workload

Raw combined calls include construction, reads (except control), cleanup, checks and boundary marker costs. Native C-call, Wasm guest, and whole-process times are distinct. No pure-read subtraction or locking-overhead estimate.

| Engine | Call | Function | Median ms [min–max] |
| --- | --- | --- | ---: |
| native | first | control | 0.0441 [0.0362–0.0493] |
| native | first | benchmark | 2.6843 [2.6015–3.2980] |
| native | first | clone_benchmark | 3.0609 [2.8835–3.1689] |
| native | fourth | control | 0.0109 [0.0106–0.0121] |
| native | fourth | benchmark | 2.4707 [2.3451–2.8831] |
| native | fourth | clone_benchmark | 2.8148 [2.6780–3.2685] |
| direct | first | control | 0.4571 [0.4253–0.5081] |
| direct | first | benchmark | 15.1588 [13.6471–17.5919] |
| direct | first | clone_benchmark | 17.6136 [16.5381–38.0193] |
| direct | fourth | control | 0.2962 [0.2523–0.3509] |
| direct | fourth | benchmark | 4.9650 [4.5711–5.9657] |
| direct | fourth | clone_benchmark | 7.4362 [7.1164–7.7945] |
| clang | first | control | 0.1858 [0.1809–0.2082] |
| clang | first | benchmark | 6.5208 [5.6810–7.1598] |
| clang | first | clone_benchmark | 4.8503 [4.5381–5.1776] |
| clang | fourth | control | 0.0639 [0.0549–0.0825] |
| clang | fourth | benchmark | 2.6248 [2.4947–2.8611] |
| clang | fourth | clone_benchmark | 3.2422 [2.9023–3.8837] |

| Engine | Call | Paired extra-copy minus borrowed ms [min–max] | Paired time ratio [min–max] |
| --- | --- | ---: | ---: |
| native | first | 0.282 [-0.129–0.483] | 1.108 [0.961–1.180] |
| native | fourth | 0.333 [0.149–0.637] | 1.139 [1.052–1.242] |
| direct | first | 2.693 [2.299–20.427] | 1.178 [1.150–2.161] |
| direct | fourth | 2.291 [1.829–2.865] | 1.475 [1.307–1.627] |
| clang | first | -1.844 [-2.091–-0.503] | 0.717 [0.702–0.911] |
| clang | fourth | 0.520 [0.393–1.240] | 1.206 [1.137–1.469] |

| Wasm artifact | Initial pages (64 KiB) | Maximum pages |
| --- | ---: | ---: |
| direct | 2 | not declared (growable) |
| clang | 2 | not declared (growable) |

| Engine/function | Whole-process peak RSS KiB |
| --- | ---: |
| native/control | 2372 |
| native/benchmark | 2372 |
| native/clone_benchmark | 2332 |
| direct/control | 52116 |
| direct/benchmark | 59388 |
| direct/clone_benchmark | 59912 |
| clang/control | 51456 |
| clang/benchmark | 58340 |
| clang/clone_benchmark | 58640 |

Cloning deliberately adds heap allocation and byte copies before the same inspection. It is an extra-work comparison, not evidence that lexical borrow checks or locks cost runtime. Construction control is reported raw; its median is never subtracted.
Native C-call timing excludes scalar-result validation and stdout flushing after invocation; whole-process time includes them. Wasm guest timing includes host marker callbacks. Marker/host overhead is not claimed equivalent across engines.
Five seeded paired rounds by default, warm unmanaged caches; observed ranges are not confidence intervals. First/fourth labels refer to a fresh process/instance with zero/three checked warmups; populated collections are rebuilt once per invocation.
Borrowed reads have a closed transitive IR nonallocation proof and source live-count/Arena-bump assertions; balanced default allocations are excluded by the IR proof, not by live count alone. RSS is one separate first-call whole-process observation of the native dlopen runner or Node host, not live heap.
No universal speedup or cross-engine equivalence of host overhead is established. Exact calls, source/tool/artifact hashes and checks are in raw.json.

Host conditions immediately before/after timing (full CPU, affinity and readable frequency-policy observations in raw.json):
- before_timing: 2026-12-06T15:21:16.439920+00:00; CPU models ['Intel(R) Core(TM) i9-9980HK CPU @ 2.40GHz']; logical CPUs 16; load averages [3.93896484375, 4.2275390625, 3.5732421875].
- after_timing: 2026-12-06T15:21:35.678424+00:00; CPU models ['Intel(R) Core(TM) i9-9980HK CPU @ 2.40GHz']; logical CPUs 16; load averages [4.2197265625, 4.263671875, 3.5986328125].
These boundary observations do not establish constant frequency, isolated CPUs or an idle host. Affinity is the allowed CPU set, not a pinning claim.
