# Paired frontend copy experiment

Seven seeded pairs per input. Only compile_path is timed; lowering and exact IR equality are outside timers. Same Python process, unmanaged caches.

| Input | Standard median ms [min–max] | Candidate median ms [min–max] | Paired median reduction |
| --- | ---: | ---: | ---: |
| examples/config-arena-report.uni | 94.453 [84.557–109.668] | 79.341 [74.825–178.899] | 17.81% |
| examples/owning-key-policies.uni | 74.023 [63.526–99.836] | 65.183 [57.010–71.007] | 18.78% |

All 28 timed compiles matched the reference lowered IR exactly. The parser candidate has one slower outlier (178.899 ms); no sample was removed. Paired ranges cross zero for that input. This measures compile_path, not full builds.
