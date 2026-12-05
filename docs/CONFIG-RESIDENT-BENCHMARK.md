# Native resident-input parser experiment

`benchmarks/config-arena/resident.uni` is a benchmark-only evaluator of the
existing arena parser. Each invocation creates a fresh Arena, parses borrowed
resident bytes, computes the same complete summary as the CLI example and drops
all parser owners and the Arena. It asserts zero live allocations before
returning a copyable report or the original operational error. Input acquisition
and textual formatting are excluded. This is a separate in-memory workload,
not the historical CLI process/pipe metric or a Wasm guest-time measurement.

Prepare and verify, without performance clocks:

```sh
python3 benchmark_config_resident.py verify --output-dir outputs/resident-none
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

There is deliberately no general measurement CLI. The owner can use the verified
runner in a quiet paired driver: call `assert_verified(directory)` before/after,
use `paired_jobs()` (five seeded rounds by default), create commands with
`runner_command(..., timed=True)` and check each via `checked_runner(...,
timed=True)`. Calls are repeated in the same process/library with resident input;
Python/ctypes/GIL, process startup and input loading are outside the C interval.
Keep none/full experiments separate and record all raw calls, ranges and
same-round paired differences without promising a runtime gain.

A measurement report must also include one checked large-input whole-process
RSS observation for each variant, outside timers. Reuse
`benchmark_optimizations.prepare_rss(directory)` to preserve/pin the existing
collector, `collect_rss(untimed_runner_command)` for each artifact, and
`check_rss_collector` afterward. RSS includes runner, input and runtime storage;
it is not live parser heap usage. Missing RSS rejects a report. No measurements
are established merely by preparing or verifying this experiment.
