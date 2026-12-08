# Persistent semantic session comparison

Same compiler revision; fixed cold → unchanged → leaf-body → public-interface order.
Compile-operation wall time includes discovery/checking/lowering and session guards/copies as applicable. It excludes bootstrap, harness guards, canonical verification, emission and execution. This is not end-to-end CLI time.
Session max_entries=1; cold/mutated requests miss, only unchanged requests hit. Fresh arm has no ParseCache or semantic cache.

| Size | Scenario | Arm | Seconds median [min–max] |
| --- | --- | --- | ---: |
| small | cold | session | 2.222 [2.180–2.333] |
| small | cold | fresh | 1.138 [1.129–1.157] |
| small | unchanged | session | 0.974 [0.952–1.000] |
| small | unchanged | fresh | 1.122 [1.101–1.151] |
| small | leaf-body | session | 2.290 [2.262–2.432] |
| small | leaf-body | fresh | 1.055 [1.044–1.058] |
| small | public-interface | session | 2.300 [2.275–2.476] |
| small | public-interface | fresh | 1.111 [1.098–1.121] |
| medium | cold | session | 11.150 [10.853–12.295] |
| medium | cold | fresh | 6.364 [6.293–6.530] |
| medium | unchanged | session | 4.125 [4.024–4.689] |
| medium | unchanged | fresh | 6.193 [6.154–6.371] |
| medium | leaf-body | session | 13.571 [12.703–14.932] |
| medium | leaf-body | fresh | 6.584 [6.186–7.102] |
| medium | public-interface | session | 13.070 [12.887–13.737] |
| medium | public-interface | fresh | 6.390 [6.109–6.762] |
| large | cold | session | 26.137 [25.531–27.781] |
| large | cold | fresh | 13.673 [13.434–13.891] |
| large | unchanged | session | 9.538 [9.251–9.874] |
| large | unchanged | fresh | 13.288 [13.240–13.571] |
| large | leaf-body | session | 32.430 [31.839–32.708] |
| large | leaf-body | fresh | 13.696 [13.476–13.756] |
| large | public-interface | session | 33.630 [33.157–35.788] |
| large | public-interface | fresh | 13.598 [12.909–13.644] |

| Size | Scenario | Paired session / fresh ratio [min–max] |
| --- | --- | ---: |
| small | cold | 1.968 [1.885–2.050] |
| small | unchanged | 0.869 [0.848–0.885] |
| small | leaf-body | 2.165 [2.143–2.331] |
| small | public-interface | 2.051 [2.048–2.255] |
| medium | cold | 1.752 [1.662–1.954] |
| medium | unchanged | 0.670 [0.632–0.757] |
| medium | leaf-body | 2.061 [2.053–2.103] |
| medium | public-interface | 2.109 [1.933–2.150] |
| large | cold | 1.946 [1.867–2.000] |
| large | unchanged | 0.718 [0.699–0.728] |
| large | leaf-body | 2.363 [2.358–2.388] |
| large | public-interface | 2.605 [2.438–2.623] |

| Size | Session scenario | Paired rebuild / session cold ratio [min–max] |
| --- | --- | ---: |
| small | unchanged | 0.436 [0.417–0.450] |
| small | leaf-body | 1.050 [0.969–1.095] |
| small | public-interface | 1.055 [0.975–1.114] |
| medium | unchanged | 0.371 [0.370–0.381] |
| medium | leaf-body | 1.214 [1.139–1.250] |
| medium | public-interface | 1.156 [1.063–1.266] |
| large | unchanged | 0.362 [0.355–0.365] |
| large | leaf-body | 1.241 [1.177–1.247] |
| large | public-interface | 1.317 [1.193–1.369] |

| Round | Size | Arm | Whole-worker peak RSS KiB |
| ---: | --- | --- | ---: |
| 0 | small | session | 231748 |
| 0 | small | fresh | 169012 |
| 0 | medium | session | 876760 |
| 0 | medium | fresh | 399520 |
| 0 | large | session | 1692336 |
| 0 | large | fresh | 750048 |
| 1 | small | session | 231844 |
| 1 | small | fresh | 168860 |
| 1 | medium | session | 877172 |
| 1 | medium | fresh | 399152 |
| 1 | large | session | 1695108 |
| 1 | large | fresh | 750796 |
| 2 | small | session | 231856 |
| 2 | small | fresh | 169016 |
| 2 | medium | session | 876904 |
| 2 | medium | fresh | 400156 |
| 2 | large | session | 1695332 |
| 2 | large | fresh | 749860 |

Whole worker process cumulative high-water RSS, including bootstrap, all compile scenarios, retained snapshot/returned IR and post-call canonical verification; not isolated per-call or cache-only memory.

Reference and measured complete IR graph fingerprints agree, including metadata and alias edges. This checks equivalence to a fresh compile, not independent numeric execution correctness.
Three or more paired rounds; observed ranges are not confidence intervals. Fixed dependency-ordered scenarios and unmanaged OS caches prevent causal attribution to one compiler phase. Separate processes per size/round/arm; arm order alternates by round.
Synthetic arithmetic scalability workload; no real-application or universal speedup claim. Source/compiler/tool pins and exact order are retained in raw.json.
