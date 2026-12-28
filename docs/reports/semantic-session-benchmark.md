# Persistent semantic-session experiment

This experiment measures compilation inside a persistent Python process. It
compares ordinary full compilation without a parse cache against complete
successful IR reuse with `SemanticSession`. It does not measure a
faster CLI invocation: separate CLI processes share no semantic session.

The workload comes from the deterministic multi-module arithmetic generator in
`tools/bench/benchmark_scalability.py`. It exercises imports and generic specialization with
an independently calculated checksum. Source-line counts describe synthetic
source, not the size or complexity of a production application. Small test
shapes establish harness correctness; they establish no large-scale performance
result.

Each mode follows the same ordered scenario sequence at fixed source paths.
The cold request populates its permitted cache, the unchanged request repeats
identical source, the leaf-body edit changes an arithmetic literal, and the
public-interface edit changes a signature and its caller. The edit states are
cumulative. A semantic hit is expected only for the unchanged whole program;
both edits require full checking and lowering. The fresh arm calls
`compile_path` and `lower` every time without `ParseCache`. The comparison does
not isolate parsing cost or establish a benefit over a parse-cache baseline.

`SemanticSession` runs through its source-only bootstrap before any compiler
imports, with `python -I -S crank_lang/incremental/compiler_bootstrap.py CLIENT`. Each size/round/arm starts a new worker; its four scenario samples share that
worker and cache.
The worker explicitly sets `SemanticSession(max_entries=1)`, retaining at most
one complete whole-program snapshot rather than the API default of eight. This
is an entry-count bound, not a byte-memory limit. The bootstrap pins compiler
sources and interpreter identity. Requests still
perform dependency discovery and identity validation; warm semantic requests
also deep-copy retained IR. Those costs belong to the measured compile call.
No backend artifact or native object-cache reuse is being timed.

The compile interval excludes source generation and edits, expected-checksum
calculation, result validation, JSON serialization, process startup and
bootstrap. Reported samples therefore describe requests made by an already
running client. They must not be used as subprocess startup or end-to-end build
speedups. Verification compares an ordered-graph fingerprint of the complete supported
IR against dedicated fresh-compilation references, including binding/source
metadata and graph aliases. Mapping insertion order is preserved: record
initializer field order determines evaluation order and side effects. Only
explicitly unordered sets are normalized without order. Unsupported graph state is rejected rather than
falling back to incomplete dumps or object representations. Fingerprinting is outside the compile timer but
inside the process RSS history. This checks structural equivalence to full
compilation; it is not an independent evaluator, guest execution, or a backend
correctness proof. Verification must establish matching results and cache
behavior before performance interpretation. Source or compiler drift invalidates
comparisons;
restoring a file after a drift failure cannot revive an invalidated session.

Peak RSS is the final process high-water observation for an entire worker. It
includes all four requests, imports, retained snapshots and temporary
allocations in that process's history. It is not the memory allocated by the current request, a steady-state
heap measurement, or an exact retained-cache size. Subtracting two high-water
values does not recover those quantities. Unit conversion must follow the
platform. The harness uses Linux `ru_maxrss` directly in KiB and converts macOS
bytes to KiB, rounding up. It rejects unknown units. Compare memory figures only under the same
workload, scenario history, platform and worker lifetime.

Samples and their order remain available alongside min/median/max summaries.
`session_over_fresh` divides session duration by fresh duration in the same
round, size and scenario, then summarizes those paired ratios. It is not the
ratio of independently summarized medians. A ratio below one means less compile
time in the session arm; above one means more. `rebuild_over_cold` divides each
session edit duration by that round's session cold duration. All durations must
be positive; a zero denominator is invalid evidence. Ratios of small timings
and few samples are particularly sensitive to scheduling, CPU frequency and
filesystem caches. Scenario order is fixed; arm order alternates by round. This is not
randomization. Run measurements only when
other work is idle, and distinguish warm operating-system caches from cold disk
conditions.

This document describes methodology and limits; it contains no measured speedup
or memory-saving claim. The focused tests use small shapes and validate evidence
and failure contracts, not statistical significance.

Run the focused small tests from the compiler repository root:

```sh
python -m unittest discover -s tests -p test_semantic_session_benchmark.py -v
```

A small verification shape can be selected explicitly:

```sh
python tools/bench/benchmark_semantic_session.py verify --output-dir /tmp/semantic-smoke \
  --sizes small --lines 40 --modules 2
```

Use a new empty output directory for each experiment. Timing requires the
verified compiler/harness and sources to remain pinned; commit the experiment
and use a clean checkout before measurement. Retain the verification evidence
and every individual round with the report. At least three rounds are needed
for measurement; small smoke timings still support no scaling conclusion.

For an explicitly requested extended run (approximately 10k, 50k and 100k lines),
run the experiment from a clean committed compiler checkout while other workers
are idle:

```sh
python tools/bench/benchmark_semantic_session.py verify --output-dir /tmp/semantic-session --sizes small medium large
python tools/bench/benchmark_semantic_session.py measure --output-dir /tmp/semantic-session --sizes small medium large --rounds 3
```

Verification performs 24 untimed compile requests: three sizes, two arms and
four ordered scenarios. The default three measurement rounds perform 72 timed
compile requests, with a new strict worker for each round/size/arm. These counts
include semantic hits as compile API requests, not full semantic rechecks.
`verification.json` retains fresh references and verified session checks; worker
`*.request.json` and `*.json` files retain configurations and receipts.
`raw.json` retains individual round records and errors; `report.md` contains
summaries, paired ratios and raw worker RSS observations. A failed/incomplete
report is not a successful experiment. Measurement refuses missing or altered
session checks, failed git-status checks, drift, and existing measurement
artifacts. Use a new directory to repeat; existing evidence is preserved.

## Bounded quick protocol

The normal short experiment is now:

```sh
python tools/bench/benchmark_semantic_session.py quick --output-dir /tmp/semantic-quick
```

It fixes one approximately 50k-line workload, cold/unchanged/leaf-body scenarios
and three paired rounds. A single 300-second deadline covers preflight and
measurement. Child workers are killed at the remaining deadline; partial
receipts are preserved, `raw.json` stays incomplete, and no performance summary
is published. A timeout is a failed experiment, not evidence of a speedup.

Full IR fingerprints run in preflight only. Measured receipts explicitly mark
`verification_scope=preflight-only`; they retain pin, source and cache checks
but do not invent per-sample fingerprints. Their RSS scope excludes canonical
IR fingerprinting and therefore differs from older full-verification worker
RSS. Existing verification is reused only for matching pins, source paths,
workload and scenario metadata. The older `verify`/`measure` modes remain
available, with medium as their default size; all-size runs require explicit
selection. This harness still measures `SemanticSession`, not the experimental
scalar-leaf `FunctionReuseSession`.

## Function-reuse comparison

A separate mode exercises the newer producer on the same arithmetic generator:

```sh
python tools/bench/benchmark_semantic_session.py quick-function-reuse \
  --output-dir /tmp/function-reuse-quick
```

The arms are `function-reuse` and `fresh-stable`. Both use stable declaration and
binding identities; the fresh arm has no retained function cache. Producer
manifest checks, snapshot work and dependency extraction are included in its
compile interval. This is not a claim about ordinary fresh CLI build cost, code
emission or runtime execution. Small acceptance tests compare emitted C and
Direct Wasm against the ordinary fresh compiler as well as exact IR against the
stable-ID compiler.

The mode keeps separate `function-reuse-verification.json`,
`function-reuse-raw.json` and `function-reuse-report.md` evidence. It requires
useful reuse on the unchanged generator before admitting timed workers. It
records eligibility, body/snapshot hits, snapshot builds and actual checked/
skipped concrete-body and ownership counts. These counters establish omitted
work, not a latency or RSS improvement.

## Emitted-C comparison

The separate bounded mode compares cached C emission against fresh stable
lowering and emission on the same deterministic arithmetic generator. Its
default `standard-50k` profile keeps the 50k protocol:

```sh
python tools/bench/benchmark_semantic_session.py quick-emitted-c \
  --output-dir /tmp/emitted-c-quick
```

Select the explicit `hosted-10k` profile for slower shared hosted runners:

```sh
python tools/bench/benchmark_semantic_session.py quick-emitted-c \
  --workload-profile hosted-10k --output-dir /tmp/emitted-c-hosted-quick
```

For the 100k scaling check, select one scenario per invocation:

```sh
python tools/bench/benchmark_semantic_session.py quick-emitted-c \
  --workload-profile hosted-100k --scenario leaf-body \
  --output-dir /tmp/emitted-c-100k-leaf
```

The profile requests 100,000 lines across 400 modules; receipts record the actual
line count. `cold`, `unchanged`, and `leaf-body` each run one exploratory paired
round after their own exact correctness preflight. Cached unchanged/edit arms
prepare a real cold cache before the selected request. Preparation is outside
the measured request but inside the invocation's 300-second deadline and process
RSS. A single pair cannot establish repeatability or a reliable speedup.

The hosted workflow's `hosted-100k` / `all` selection fans out these three
scenarios to independent runners, with separate receipts and deadlines. Compare
candidate and fresh only within each scenario's runner; do not combine timings
across runners. Queueing, runner setup and artifact upload are outside the
300-second driver limit. A timeout preserves incomplete evidence; it does not
trigger a retry or a longer deadline.

The 10k and 50k profiles retain their three-scenario sequence and three paired
rounds under one 300-second deadline. Full-sequence 100k CLI mode remains
available with `--scenario all`, but is not the hosted default: the first hosted
attempt spent about 277 seconds on exact preflight and timed out during its first
measurement worker. Its preflight passed; its timings are incomplete.

The `emitted-c` arm uses `CEmissionSession`; `fresh-stable` compiles through
stable-identity lowering and calls `CBackend.generate()` for every state. Both
arms run the selected scenarios in the profile's paired rounds.
The shared 300 second deadline includes preflight and all workers. Preflight
checks canonical IR and the complete ordered C/native output bundle against the
fresh-stable arm, and requires nonzero body reuse on unchanged and leaf-body
states before measurements start. Timed workers omit both fingerprints and
retain only source/compiler pins, cache counters, compile-plus-emission elapsed
time, and process peak RSS. Returned IR and bundles are dropped between states
in both arms.

This compares frontend compilation plus C emission. It excludes native
compilation, linking, and execution, and does not claim CLI build latency. The
three-round profiles are descriptive observations, not confidence intervals;
the single-round 100k probe cannot establish repeatability.
Evidence uses `emitted-c-verification.json`, `emitted-c-raw.json`, and
`emitted-c-report.md`, separate from existing benchmark modes.

### Module lowering without C emission

Run the semantic-only comparison from a clean checkout.

```sh
python3 tools/bench/benchmark_semantic_session.py quick --module \
  --output-dir /tmp/crank-module-lowering-50k
```

This uses the 50,000-line generated workload. Each worker checks a cold entry,
repeats the unchanged source and then applies a leaf-body edit. The fresh arm
uses ordinary checking and lowering. The module arm retains checked modules
between requests and returns the joined IR. Neither arm emits C.

The preflight verifies the joined IR against an independent clean lowering.
The fingerprints describe each compiler's own object graph. Module identifiers
and binding numbers can differ. The timed rounds use the same source files and
exclude verification. Compare checked and reused module counts alongside the
three pairs of timings. A whole-program fallback cannot count as module reuse.

For the full sequence, include the public-interface edit and its caller.
Choose the sizes at verification time. Measure against those exact files in
the same output directory, separate from a quick run.

```sh
python3 tools/bench/benchmark_semantic_session.py verify --module \
  --sizes small medium large --output-dir /tmp/crank-module-full
python3 tools/bench/benchmark_semantic_session.py measure --module \
  --rounds 3 --output-dir /tmp/crank-module-full
```

Full measurement verifies every joined result against clean lowering after
the timer stops. Each arm must reproduce its own verified graph fingerprint.
The public edit changes both `worker0.crk` and `main.crk`. The module arm must
recheck at least two modules and reuse unchanged work. The report lists
checked and reused counts per size. Whole-worker peak memory includes
verification and later timings can reflect its effects on memory and caches.
Compare full rounds separately from quick rounds.

The files `module-lowering-verification.json`, `module-lowering-raw.json`
and `module-lowering-report.md` preserve the verification record, individual
measurements and summary. Full and quick runs have distinct phase names.

### Module compiler measurements

The two C benchmarks accept `--module` to compare a resident module store with
fresh stable compilation. Run from a clean checkout and use separate output
directories for the two return contracts.

```sh
python3 tools/bench/benchmark_semantic_session.py quick-emitted-c --module \
  --workload-profile hosted-10k --output-dir /tmp/module-compile-10k
python3 tools/bench/benchmark_semantic_session.py quick-emitted-c-artifact --module \
  --workload-profile hosted-10k --output-dir /tmp/module-emit-10k
```

Both modes check the complete ordered C bundle against the fresh reference.
The compile mode also checks the joined IR with `program_join.verify` before
timing. The artifact mode returns only the bundle. A module fallback disqualifies
the sample. Keep module counts separate from C body hits when interpreting a
warm request. See [module profiles](semantic-session-profile.md#module-compiler-profiles)
for pass attribution and the distinction between clean lowering and raw IR
fingerprints.

### Artifact-only emitted C

`quick-emitted-c-artifact` is a separate mode for the `CEmissionSession.emit()`
return contract. It compares the complete C bundle without returning an IR:

```sh
python tools/bench/benchmark_semantic_session.py quick-emitted-c-artifact \
  --workload-profile hosted-100k --scenario cold \
  --output-dir /tmp/emitted-c-artifact-100k-cold
```

Its candidate receipt claims `complete-emitted-bundle` coverage and makes no
candidate IR fingerprint claim. Exact preflight first records a full IR and
ordered bundle fingerprint from the fresh-stable reference, then requires the
artifact-only candidate's complete ordered bundle fingerprint to match. Timed
workers omit IR and bundle hashing. The fresh reference and artifact-only
candidate run in separate strict-bootstrap workers against pinned sources and
tools. Split warm/edit scenarios seed one untimed cold `emit()` in the
candidate worker; the cold scenario has no setup request.

The artifact-only mode has its own format, verifier, work directory and
evidence files (`emitted-c-artifact-verification.json`,
`emitted-c-artifact-raw.json`, and `emitted-c-artifact-report.md`). It uses the
same profiles, scenario rules and 300-second end-to-end cap as the inspectable
mode. `emit()` and `compile()` return different data and retain different
snapshot state, so their measurements are labeled separately and are not
substitutes for the historical inspectable compile comparison.

For a shared-runner observation, manually dispatch the
[`emitted C benchmark` workflow](../../.github/workflows/benchmark-emitted-c.yml).
Its compiler benchmark mode defaults to `hosted-10k`; the workload selector also
offers `standard-50k` and `hosted-100k`. It uses a standard Ubuntu 24.04 x64 runner,
runs Python compilation and C
emission only, and uploads the environment record, report, hashes, raw rounds,
and any incomplete receipts. The workflow serializes this benchmark family and
does not cancel an active run. Its 15-minute job timeout includes runner setup,
artifact upload, and the harness's stricter 300-second end-to-end deadline.
Choose the workflow's separate `artifact` mode to run the artifact-only
comparison; its receipt and report paths use the `emitted-c-artifact-` prefix.

GitHub-runner results are informational shared-CI observations. Compare runs
only alongside their recorded runner image, CPU, memory, load and commit; do not
combine them with laptop archives or treat them as controlled hardware
comparisons. Neither the workflow nor the measurements claim a speedup or
end-to-end native build improvement.

Each profile fixes its workload, with `standard-50k` remaining the default.
The selected scenarios, the profile's fixed paired-round count and the shared
300-second deadline remain mandatory. Full IR fingerprinting is preflight-only.
No easier probe functions are inserted into the measured workload. Existing
semantic-session archives and mode semantics remain intact.
