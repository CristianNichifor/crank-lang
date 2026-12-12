# Native resident-input parser experiment

`benchmarks/config-arena/resident.crk` is a benchmark-only evaluator of the
existing arena parser. Each invocation creates a fresh Arena, parses borrowed
resident bytes, computes the same complete summary as the CLI example and drops
all parser owners and the Arena. It asserts zero live allocations before
returning a copyable report or the original operational error. Input acquisition
and textual formatting are excluded. This is a separate in-memory workload,
not the historical CLI process/pipe metric or a Wasm guest-time measurement.

Prepare and verify, without performance clocks:

```sh
python3 tools/bench/benchmark_config_resident.py verify --output-dir outputs/resident-none
```

Default native compilation uses `-O2`, conservative floating-point options and
no LTO. `--lto full` is optional and applies the same flags to both compilers.
The baseline defaults to full commit
`638735c697dded21749cacbb80c22fe10c332760`; `--baseline` can select an explicit
available commit. Git history and Python 3.12+ tar data-filter support are
required. The harness archives that baseline and copies pinned candidate sources,
supplies the identical wrapper to both, and checks that parser/core sources have
not changed. No branch or worktree is changed.

The adapter derives the evaluator symbol, slice/result/report C types, report
field names and native layouts from each compiler's emitter. Static assertions
check representation size/alignment. It is appended as a normal native entry
unit and uses `native_build.build_objects`; production module boundaries and
none/full LTO choices remain intact. It never fabricates an owning Buffer and
does not establish a public pointer/aggregate ABI. The host owns the input bytes
for the whole runner/library lifetime; the language receives a borrowed slice
and returns no owner or alias into that input.

The C runner loads the complete input before calls. Its optional
`CLOCK_MONOTONIC` interval surrounds only the typed evaluator call, including
fresh-Arena creation, parsing, summary and cleanup. Slice setup, operational-error
classification, exact report/live-count checks and JSON output occur outside the
interval. Warmups and no-clock calls do not call `clock_gettime`. Exact
`allocation failed` and `invalid arena size` errors retain separate codes;
unexpected operational errors reject the run rather than becoming OOM results.

Verification covers all 223 shared oracle cases, insufficient/invalid-budget
errors followed by valid recovery, and repeated checked small/medium/large
workloads. Every field, status and zero live-owner count is checked on every
warmup/call. Input bytes are checked unchanged by the untimed library helper.
The record pins sources, archive, common wrapper, tools, generated adapter/layout
metadata, artifacts, inputs, flags, commands and oracle fingerprint. A dirty
verification is useful during development but cannot qualify for measurement.

After committing the harness and obtaining explicit owner clearance for a quiet
machine, measure the existing verified artifacts without rebuilding:

```sh
python3 tools/bench/benchmark_config_resident.py measure --output-dir outputs/resident-none \
  --quiet-clearance --rounds 5 --seed 731947 --warmups 3 --calls 5
```

The owner must explicitly authorize the timed run; supplying `--quiet-clearance`
records that authorization and quiet-machine assertion. Do not run this command
merely to validate a change. The measurement tests use synthetic runner records
and do not execute benchmark or guest timers. A development verification with
dirty sources cannot qualify: commit first, then prepare a fresh clean
verification. For a comparison against the pre-change baseline, prepare with
`verify --baseline 24d0950` (or its full commit); measure reuses exactly the
baseline recorded in that verification. `--lto` and `--baseline` are preparation
options, not ways to alter an existing measurement's artifacts.

Measurement refuses source/tool/artifact/input/oracle drift, dirty verification,
existing `raw.json`, `report.md` or `measurement.partial.json`, and any previous
`measurement.started` marker.
An interrupted or rejected attempt requires fresh verified artifacts. Completed
raw jobs are saved atomically after each process in `measurement.partial.json`; a caught
failure also produces a `raw.json` with `status: failed` and the error. A failed
attempt produces no successful Markdown summary. It checks
all oracle and operational/recovery cases before and after timing, outside the
C timer, and rechecks the verification file digest and all pinned evidence.
None/full experiments use separate directories.

`--rounds` accepts 3–30 rounds, `--warmups` 0–20 and `--calls` 1–100 per process.
`--workloads small medium large` can select distinct timed workloads; the default
is all three. Every seeded round shuffles workload order and baseline/candidate
order within each adjacent pair. The runner repeats calls with resident input,
checks every report field/status and zero live-owner count after each call, and
retains warmups and every measured nanosecond value in `raw.json`, with commands
and execution order. Python/ctypes/GIL, process startup and input loading are
outside the C interval.

Each matched round uses the median measured call time for its baseline process
and its candidate process. The raw report retains each pair, candidate minus
baseline differences, and candidate / baseline ratios. `report.md` shows the
median and min/max across those round pairs, with baseline/candidate time
ranges. Calls within one process are not treated as independent paired rounds.
No runtime gain is promised; the metric excludes process startup and does not
establish historical CLI process-time or Wasm guest-time improvements.

Before and after timing, the harness records CPU model, affinity, load average,
frequency/governor policies and boost context through the existing host snapshot
helper. Missing observations stay explicit. These observations provide context;
they are not proof that the machine was isolated or quiet.

The report also requires one checked large-input whole-process RSS observation
per variant, even when only small/medium timing is selected. Collection uses the
existing pinned native wait4 supervisor, preserved with
`benchmark_optimizations.prepare_rss`; collector hashes are checked afterward.
The supervisor may be prepared before measurements; neither measured runner nor
compiler is rebuilt. RSS calls have timers disabled and exact report/live-owner
checks. Missing RSS rejects the report. RSS is the kernel peak in KiB for the
whole native runner process, including input and runtime storage and the native
launcher's small pre-exec baseline; valid zero readings remain valid. It is not
live parser heap usage, Python driver memory, or resident evaluator time. The
RSS observations and timer results must be interpreted separately.

`raw.json` includes the full verification evidence before and after, its digests,
source/tool/artifact hashes, all-case check counts, raw timed jobs, same-round
pairs, and separate RSS records. `report.md` provides the readable summary.
No measurements are established merely by preparing or verifying this experiment.
