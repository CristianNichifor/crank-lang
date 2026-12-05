# Allocator foundation checkpoint

Measured source commit: `36cdbe3b62cca90cdda1a4e1433f2403dbc4a8c9`.
Command: `python3 -u benchmark_config_arena.py measure --output-dir /tmp/config-arena-36cdbe3-quiet --samples 5`.

The compiler foundation integration passed 1,129/1,129 conformance checks, 115
native sanitizer fixtures and 598 differential entry comparisons over 150
supported fixtures. Subsequent CI-only timeout handling was separately tested;
its default remains 600 seconds and it does not change code generation.

The owner requested another benchmark after implementation. All project workers
paused; the run used a clean committed tree outside tracing and exited 0.
Five seeded rounds produced 35 build samples, 135 execution samples and seven
separate exact-child RSS observations. All 1,585 preflight checks passed and
post-run source/artifact hashes matched. The first-minute load was 2.98 before
and 4.59 after the run, with powersave governor and turbo enabled. No system
settings were changed; this is project-only quiet, not machine-wide isolation.

RSS includes the whole native process or Node host, not live parser heap. Each
variant has one separate large-input RSS observation outside timed samples.
Native process wall and Wasm guest time are distinct metrics. Historical runs
are not paired controls and do not establish causal performance changes.

The workload remains the hosted arena parser. Fixed-region and generic-key
features are validated foundations in this source checkpoint, not new timed
workloads. All reference ports use custom bounded bump storage; runtime/layout
and input-allocation differences remain documented in the benchmark README.

These are byte-identical copies of the original report/raw data. SHA256SUMS
covers original run evidence. Artifact binaries and collector remain under the
output directory recorded in raw.json. Earlier archives are unchanged.

Independent read-only review verified 108 source pins against commit blobs and
working files; all seven artifact inventories; collector hashes; corpus and
workloads; 1,585 checks; every seeded build/execution position; seven RSS values;
and exact report rendering. Normalized build commands and tool versions match
5fc5e15, but generated Unified code and measurement windows differ.
