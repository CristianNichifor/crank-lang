# Measurement provenance

Measured clean commit `3ddf8b8d45781cc96e0a023e6d94394d9a513baf` after the combined gate passed 1,136/1,136 cases, 116 sanitizer fixtures and 604 Direct/Clang comparisons over 151 supported fixtures. The earlier failed gate exposed cache publication during a failed combined build; its test was retained and the regression fixed before this snapshot.

The runtime run exited 0 with 1,585 preflight checks, 35 build samples, 135 execution samples, 90 checked warmups and seven separate exact-child RSS observations. Independent read-only audit verified all 114 source pins, artifacts, collector, seeded orders, cache receipts and exact report rendering. Native timed builds reused all eight objects in every round; the separate paired experiment quantifies cache reuse on this same snapshot.

The unchanged hosted-arena parser workload does not directly exercise generic owning-key collections or fixed-region allocation. Those features have separate correctness evidence. Runtime results are mixed; no general execution-speed improvement is established. Earlier archives are separate source snapshots and machine windows, not paired causal controls. Historical native full-compilation timings are not the same workload as current warm incremental builds.

The user authorized the quiet machine window. Project workers were idle; no machine-wide isolation or governor change was applied. One-minute load averages were 7.04 at start and 5.16 at finish, powersave governor with turbo enabled. Ranges are observed extrema, not confidence intervals. RSS is whole-process peak, not live parser heap.

Raw files and runtime report are byte-identical copies. Absolute paths are retained as provenance. No GitHub/ARM64 execution is claimed.
