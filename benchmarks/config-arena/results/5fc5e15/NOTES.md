# Hosted arena parser checkpoint

Measured source commit: `5fc5e158164610bc7c7a7a0b4417fc51388858cf`.
The user authorized the quiet window. All project workers paused while the five-round measurement ran from a clean worktree of that commit. Unfinished fixed-region changes in the primary workspace were excluded. No machine settings were changed.

Command: `python3 -u benchmark_config_arena.py measure --output-dir /tmp/config-arena-5fc5e15-quiet --samples 5`.

The run exited 0 with 1,585 correctness checks, 35 builds, 135 timing samples and seven separate peak-RSS observations. Sources and artifacts were rehashed after measurement. The worktree remains available because raw commands and source paths refer to it; artifacts remain in the output directory.

RSS is Linux wait4 peak resident memory of the exact child process, captured by the native supervisor recorded in raw.json. It includes runtime/Node/GC overhead, is one separate large-input observation per variant, and is not live parser heap or reserved arena capacity. It does not depend on /usr/bin/time.

The 1-minute load was 3.84 before and 4.62 after the run. The governor was powersave with turbo enabled. This was a project-only quiet window, not machine-wide isolation. Native process and Wasm guest columns are different measurements. Historical hashed-parser runs used different compiler versions and machine conditions; they are not paired controls for an arena speedup claim.

All reference parsers use custom bounded bump storage, not Rust bumpalo or Zig std.heap.ArenaAllocator. Runtime/layout and input allocator differences remain. See the benchmark README and raw command inventory.

raw.json and report.md are byte-identical copies of the original output; SHA256SUMS covers the archived run evidence. No historical results were overwritten.

Independent read-only review verified all 94 source pins against both the worktree and commit blobs; all seven artifact hashes/sizes; emitted memory limits; the RSS collector source/binary; corpus fingerprint and workload bytes; all 1,585 checks; the seeded order of all 35 builds and 135 execution samples; seven RSS observations; and byte-exact report rendering.
