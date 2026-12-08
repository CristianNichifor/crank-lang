# Persistent semantic session comparison

Same compiler revision; fixed cold → unchanged → leaf-body → public-interface order.
Compile-operation wall time includes discovery/checking/lowering and session guards/copies as applicable. It excludes bootstrap, harness guards, canonical verification, emission and execution. This is not end-to-end CLI time.
Session max_entries=1; cold/mutated requests miss, only unchanged requests hit. Fresh arm has no ParseCache or semantic cache.

| Size | Scenario | Arm | Seconds median [min–max] |
| --- | --- | --- | ---: |
| small | cold | session | 2.393 [1.971–2.809] |
| small | cold | fresh | 1.312 [1.169–1.487] |
| small | unchanged | session | 1.127 [1.096–1.283] |
| small | unchanged | fresh | 1.253 [1.251–1.452] |
| small | leaf-body | session | 2.170 [2.140–2.644] |
| small | leaf-body | fresh | 1.118 [1.101–3.209] |
| small | public-interface | session | 2.347 [2.130–2.554] |
| small | public-interface | fresh | 1.339 [1.291–4.088] |
| medium | cold | session | 18.419 [8.879–24.136] |
| medium | cold | fresh | 7.118 [6.387–7.260] |
| medium | unchanged | session | 4.034 [3.998–4.862] |
| medium | unchanged | fresh | 6.962 [6.210–19.527] |
| medium | leaf-body | session | 10.787 [10.752–11.799] |
| medium | leaf-body | fresh | 7.614 [7.332–7.849] |
| medium | public-interface | session | 10.848 [10.709–11.938] |
| medium | public-interface | fresh | 7.886 [7.397–10.117] |
| large | cold | session | 24.631 [22.404–50.095] |
| large | cold | fresh | 14.601 [13.493–14.725] |
| large | unchanged | session | 11.366 [10.653–11.979] |
| large | unchanged | fresh | 14.843 [14.628–37.772] |
| large | leaf-body | session | 28.809 [26.045–34.156] |
| large | leaf-body | fresh | 15.463 [14.731–17.634] |
| large | public-interface | session | 28.547 [24.727–34.325] |
| large | public-interface | fresh | 16.835 [13.624–17.448] |

| Size | Scenario | Paired session / fresh ratio [min–max] |
| --- | --- | ---: |
| small | cold | 1.823 [1.686–1.888] |
| small | unchanged | 0.884 [0.875–0.901] |
| small | leaf-body | 1.913 [0.824–1.971] |
| small | public-interface | 1.590 [0.625–1.819] |
| medium | cold | 2.884 [1.223–3.391] |
| medium | unchanged | 0.579 [0.249–0.644] |
| medium | leaf-body | 1.467 [1.417–1.503] |
| medium | public-interface | 1.376 [1.180–1.448] |
| large | cold | 1.825 [1.521–3.431] |
| large | unchanged | 0.718 [0.301–0.819] |
| large | leaf-body | 1.863 [1.477–2.319] |
| large | public-interface | 2.039 [1.417–2.095] |

| Size | Session scenario | Paired rebuild / session cold ratio [min–max] |
| --- | --- | ---: |
| small | unchanged | 0.471 [0.457–0.556] |
| small | leaf-body | 0.941 [0.894–1.101] |
| small | public-interface | 0.981 [0.909–1.080] |
| medium | unchanged | 0.217 [0.201–0.454] |
| medium | leaf-body | 0.584 [0.489–1.215] |
| medium | public-interface | 0.589 [0.495–1.206] |
| large | unchanged | 0.475 [0.227–0.486] |
| large | leaf-body | 1.057 [0.682–1.286] |
| large | public-interface | 1.004 [0.685–1.274] |

| Round | Size | Arm | Whole-worker peak RSS KiB |
| ---: | --- | --- | ---: |
| 0 | small | session | 208348 |
| 0 | small | fresh | 168904 |
| 0 | medium | session | 732932 |
| 0 | medium | fresh | 399696 |
| 0 | large | session | 1426892 |
| 0 | large | fresh | 750536 |
| 1 | small | session | 208704 |
| 1 | small | fresh | 168696 |
| 1 | medium | session | 732992 |
| 1 | medium | fresh | 399316 |
| 1 | large | session | 1420800 |
| 1 | large | fresh | 750356 |
| 2 | small | session | 208196 |
| 2 | small | fresh | 168484 |
| 2 | medium | session | 733216 |
| 2 | medium | fresh | 399452 |
| 2 | large | session | 1421696 |
| 2 | large | fresh | 750596 |

Whole worker process cumulative high-water RSS, including bootstrap, all compile scenarios, retained snapshot/returned IR and post-call canonical verification; not isolated per-call or cache-only memory.

Reference and measured complete IR graph fingerprints agree, including metadata and alias edges. This checks equivalence to a fresh compile, not independent numeric execution correctness.
Three or more paired rounds; observed ranges are not confidence intervals. Fixed dependency-ordered scenarios and unmanaged OS caches prevent causal attribution to one compiler phase. Separate processes per size/round/arm; arm order alternates by round.
Synthetic arithmetic scalability workload; no real-application or universal speedup claim. Source/compiler/tool pins and exact order are retained in raw.json.
