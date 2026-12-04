# Audited measurement context

Measured compiler/source snapshot: `d2ef56e7114822d3505342db39f18469cfa8fa31`.
The user explicitly confirmed a quiet machine. Project workers performed no
builds, tests or guest execution during measurement. No machine-wide isolation
was enforced and power settings were unchanged: powersave, turbo enabled.
One-minute load was 3.19 before launch and 5.52 immediately after completion;
the exact UTC timestamps and all three load averages are in the adjacent
machine-start.json and machine-end.json.

The process exited zero. All 1,585 preflight checks, 135 timed executions and
90 warmup calls passed; 35 builds completed. Source, input and artifact hashes
remained stable. An independent read-only audit rechecked all 73 source pins,
seven artifacts, workload/fingerprint data, all seeded build/execution orders,
and byte-exact report regeneration from the raw JSON. Each timing cell has five
samples. No peak-memory comparison is established: RSS was unavailable.

The raw JSON and generated report are copied byte-for-byte from the measured
outputs, without editorial changes:

- raw.json SHA-256: `620763fa465c1655c935d62aea8f6d42337517f46b9e171954954769e7ab5a52`
- report.md SHA-256: `ab18e282b68529d064fe85868ca985495b6c0d319c197561e2f779a24d4cdca4`

## Interpretation limits

This compares library/algorithm implementations plus compilers. All variants
use chained duplicate indexes with the same hash and owned composite keys, but
Unified relocates entries through scratch storage during rehash while the ports
partition directly. Allocation, representation, Unicode validation and runtime
costs differ. See ../../README.md for the full protocol.

The large-input native medians are Unified 4.068 ms, C 3.505 ms, Rust 3.926 ms,
Go 4.794 ms and Zig 4.739 ms. These include process startup, input/output and
cleanup. The observed ranges overlap; five samples do not establish universal
language rankings or equivalence.

Large-input Wasm guest medians are Direct 25.246 ms first / 30.681 ms fourth,
and Clang 187.568 ms first / 187.912 ms fourth. The gap is observed, not causally
explained by this experiment. A fourth call is not guaranteed steady state:
tiering and allocator reuse may affect it. Native process and guest times are
different metrics and must not be directly compared.

Both Wasm artifacts start with two 64-KiB pages, with no declared maximum, and
may grow. Bounded-memory correctness probes used different configurations.
Historical linear-parser measurements differ in source snapshot and machine
conditions; they are not a controlled causal baseline for this run.
