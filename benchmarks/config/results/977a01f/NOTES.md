# Measurement context

The raw JSON and generated report are exact copies of the measured outputs.
Independent review checked the source and artifact hashes, sample counts and
selected rendered statistics against the raw data. All 1,564 preflight checks
passed; the run completed five rounds, 35 builds and 135 timed executions.

This was a project-only quiet window on a heavily loaded shared machine.
The prelaunch load snapshot was 49.09 / 22.50 / 14.70. The second snapshot
was collected about 18 minutes after completion; it is **not** an at-finish
load reading. Both snapshots are preserved alongside this note. Powersave
and no_turbo=0 were unchanged. The wide timing ranges should not be used to
claim a causal improvement or regression against historical runs.

Native Unified, Clang Wasm and Zig artifact sizes differ from the separate
verification build. Review found the differing output-directory strings in
their debug-bearing artifacts; the verification directory name was eight
characters longer. Direct Wasm, C, Rust and Go artifacts were identical.
Sizes are as-built, not normalized release sizes. RSS was unavailable.

SHA-256:

- raw.json: `a8fa9226887828a1be336355edd6ddc5cfea7f7010fdc6176bf3ac42c941e857`
- report.md: `c413f0f78f51d9ed5d3edb5eda2ef1a289ad2c1ff0e931fb60cb13d5762da5c9`
