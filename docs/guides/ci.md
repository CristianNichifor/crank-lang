# Correctness CI

Pull requests and pushes to `dev` run correctness checks on native GitHub-hosted
x64 and ARM64 runners. A feature-branch push does not start a second copy of the
pull-request workflow. Manual dispatch remains available.

The units run as 48 shards and the corpus as 24, in isolated checkouts. x64
divides them over six and three jobs, ARM64 over four and two, and each
architecture runs one complete Wasmtime phase: sixteen phase jobs in total,
followed by one same-architecture aggregate job per architecture. x64 has more
jobs because its hosted runners are slower and uneven: the same tests took 1.1
to 1.8 times as long as on ARM64, depending on the machine a job got. A shard
keeps about one core busy, so a job runs as many shards at once as its runner
has cores and starts the next when one ends. Each shard writes its own receipt
and detail directory, so the aggregate checks exactly what it would if every
shard had its own job.

The account appears to run at most 20 jobs at once. The three kernel jobs
therefore wait for a short Wasmtime job, so that the unit jobs do not queue
behind them.

On 29 December 2026, six [nightly generator jobs](https://github.com/CristianNichifor/crank-lang/actions/runs/52491338261)
and all five [Windows jobs](https://github.com/CristianNichifor/crank-lang/actions/runs/52496673145)
were running when [one x64 unit job](https://github.com/CristianNichifor/crank-lang/actions/runs/52497142245/job/162414323592)
entered the queue. It waited 8 minutes 31 seconds. The overlap alone cannot
explain the full wait. Scheduled runs now start at most four of the seven
40-minute generator groups and three of the five Windows jobs at once.
This can lengthen the nightly runs. Manual dispatch keeps both full matrices
available in parallel. Pull requests still use one focused Windows job.

- **Units:** all 48 shards independently perform full unittest discovery, then
  run the tests `divide` in `scripts/ci_units.py` gives them. It works by the
  times in `scripts/unit_times.json`. A module stays on one shard, since every
  further shard builds the module's fixtures again; only one longer than a
  quarter of a shard is divided into its classes, and those into their tests.
  The classes in `SHARED_FIXTURES` stay together even above that threshold.
  Each builds its programs once per architecture. [PR #428](https://github.com/CristianNichifor/crank-lang/actions/runs/52328201968)
  spread the HTTP service tests across 22 shards per architecture, each building
  six executables. [PR #429](https://github.com/CristianNichifor/crank-lang/actions/runs/52336275497)
  ran that fixture on one shard. Each of the other eight classes now grouped
  this way previously ran on four to eighteen shards per architecture.
  In [PR #440](https://github.com/CristianNichifor/crank-lang/actions/runs/52392968131),
  three unit tests built the same corpus plans in three processes. Grouping
  them shares the cached test names and plans while still compiling shard
  zero again to verify repeatability. The initial combined estimate is 71
  seconds after removing two repeated planning costs (43 and 61 seconds).
  The hashed configuration class also builds its two native programs once
  per architecture instead of once on each of six shards.
  In [#443](https://github.com/CristianNichifor/crank-lang/actions/runs/52479882981)
  and [#458](https://github.com/CristianNichifor/crank-lang/actions/runs/52476915314),
  the map compaction fixture ran on four shards, standard programs created six
  separate toolchain caches and client tests built their fixture on 17 shards
  per architecture. Each class now shares one setup per architecture. The six
  standard programs still build in separate output directories.
  Every job and the aggregate compute the same division from the same checkout,
  and stale or missing times make shards uneven, never incomplete.
  Receipts retain raw test IDs plus global occurrence IDs, so duplicate unittest
  IDs remain distinguishable and the aggregate can prove every discovered
  occurrence appears exactly once. Existing conditional skips and integration
  tests remain included.
- **Corpus:** fixture labels are sorted and assigned by ordinal modulo 24.
  Each fixture and all of its compile/runtime operations stay on one shard. The
  native sanitizer task and required Direct Wasm coverage task run on shard zero.
  The aggregate checks the exact task and operation unions and requires all
  required direct-Wasm coverage.
- **Wasmtime:** the complete standalone-runtime schedule, including bounded-memory
  allocation failure and same-instance recovery checks, runs once per architecture.

Some unit tests need GDB, Valgrind or the ports of the config parser.
The native crypto and TLS tests need `libssl-dev`, and the SQLite store and
documentation index tests need `libsqlite3-dev`. `kernel reproducible C (x64)` installs the tools and runs
these tests with `scripts/ci_tool_tests.py`, where a skipped test is a failure.
That job has the most room: in four runs of 2026-12-25 it ended 3.6 minutes or
more before the last unit job, and the tests need about two minutes of CPU time.
A test that asks for GDB, Valgrind, OpenSSL or SQLite must be in the script's list
(`tests/test_ci_tool_tests.py`).

A program in a folder of `tests/pass`, `tests/exit` or `tests/trap` is not part of
the corpus: `tests/test_program_folders.py` fails until a unit test names it.

The required checks remain `correctness (x64)` and `correctness (arm64)`. Each
aggregate requires all 48 unit receipts, all 24 corpus receipts and the one
Wasmtime receipt to succeed. It validates shard identity and coverage,
checkout/source identity, architecture and workflow run/attempt across every
receipt. Missing, duplicate, stale, failed, cancelled or skipped phase evidence
cannot yield a successful aggregate. Conditional individual unittest skips
remain recorded; they are not phase skips.

The shard counts are `SHARD_COUNTS` in `scripts/ci_aggregate.py`;
`tests/test_ci_workflow_shards.py` holds the workflow matrix, the aggregate and
the release check to them.

After checkout, `scripts/compile_bytecode.py` compiles the Python code once.
Jobs set `PYTHONDONTWRITEBYTECODE`, so without this step each of the thousands
of `crank` processes compiles the compiler's modules again. Measured locally in
CPU time: `crank call` 1.06 s without and 0.21 s with bytecode, one corpus shard
of 60 83 s and 42 s, two unit shards of 60 543 s and 360 s. The bytecode carries
the hash of its source, which Python checks at every import, so a test that
edits a copy of the compiler never runs stale code.

Every job repeats pinned tool setup. This trades more runner work for shorter
potential elapsed time; queue time and the slowest phase can limit the benefit.
Do not infer a speedup from the workflow structure alone.

## Docs-only pull requests

A pull request whose merge commit changes only documentation still reports
every check under its usual name, but skips the heavy steps in seconds.
`scripts/ci_docs_only.sh` compares the merge commit with its first parent and
writes `docs-only=true` when every changed path is under `docs/`, ends in
`.md` (`SPEC.md` included: no test or script reads it), is `LICENSE`, or is
an issue or pull-request template. Any other path, a push to `dev`, a manual
dispatch or an unexpected checkout writes `false`, and everything runs.

- `compiler correctness`: a small `detect docs-only change` job passes the
  result to every phase job (`skip` input of `correctness-phase.yml`),
  which then runs no steps. `correctness (x64)` and `correctness (arm64)`
  still require the detection and every phase job to succeed, then skip the
  receipt aggregation.
- `benchmark changes` and `benchmark cachegrind` run the detection right
  after checkout and skip every later step.

Workflow-level `paths-ignore` is not used: a required check that never
reports blocks the merge.

## Jobs reuse earlier runs of the same inputs

Running a job again on inputs it already passed proves nothing new: a re-push
of the same content, a rerun after a cancelled job, a dev merge that leaves the
tested files unchanged, or the squash push to `dev` of a pull request tested
on the same tree. Each job group therefore has a key, and the job
`reuse tested inputs` (`scripts/ci_reuse_tested_inputs.py`) skips a group
when an earlier run passed the same key.

A key hashes the group name, a version and:

- the mode, git object and path of every tracked file. Only `cachegrind`
  leaves out `docs/` and top-level `*.md`: nothing it runs opens them. The
  correctness groups keep them, since unit tests run documentation examples,
  every phase receipt inventories every tracked file (`ci_verify.py`),
  `check_wasmtime.py` hashes the portability guide and the kernel check
  copies the whole checkout. Workflows, scripts and pinned requirements are
  files like any other;
- the tool versions of the group's runner, printed by
  `scripts/ci_tool_versions.sh` in the called workflow
  `ci-tool-versions.yml` (jobs `tools (x64)`, `tools (arm64)`) without
  installing anything: `ImageOS`, `ImageVersion`, the architecture, the
  Python and Node versions, the pinned Wasmtime, every package apt would
  install for `ci_bootstrap.sh` (Clang, LLD, compiler-rt, build-essential,
  plus Valgrind for cachegrind, and GDB, Valgrind, `libssl-dev` and `libsqlite3-dev` for the x64 kernel job)
  and the installed version of each, gcc, make, libc and binutils;
- for `cachegrind`, the same files at the base it compares with.

| Group | Jobs | Tools of |
| --- | --- | --- |
| `units-x64`, `units-arm64` | unit shards of one architecture | that architecture |
| `corpus-x64`, `corpus-arm64` | corpus shards | that architecture |
| `wasmtime-x64`, `wasmtime-arm64` | Wasmtime | that architecture |
| `kernel` | `kernel K0 checks (x64)`, `kernel reproducible C (x64)`, `kernel check cache (x64)` | x64 |
| `cachegrind` | `cachegrind and paired timing (x64)` | x64 |

So a documentation change can skip only `cachegrind`; any other change
runs every group whose key it touches. A docs-only pull request still skips
the correctness phases by its own rule (see above).

Every run uploads one marker artifact, `tested-inputs-<index>`, holding the
commit it tested, its base and every group key. The index hashes the tools and every
file except `docs/` and top-level `*.md`, so the exact-name search (every page) finds candidate
runs; nothing in the marker is trusted. A docs-only pull request uploads none,
since its jobs pass without testing. A group is reused only when one candidate
run passes every check:

- it belongs to this repository, not a fork, ran the same workflow file, and
  was a pull request or a push to `dev`;
- every job of the group concluded in success there (a job of a called
  workflow is listed as `<caller job> / <called job>`);
- the key recomputed with git at its head commit, and at the commit its marker
  says it tested (for a push, that must be the head itself), equals this run's.
  The commits are fetched when the checkout lacks them.

This run must itself be a pull request or a push to `dev` (a manual dispatch
and other pushes test afresh); on a push, `dev` must already have the
compiler archive caches, because pull requests read only their own caches and
those of their base branch. A failed check runs the group; an API error runs
every group. The job log names, for each group, the reused run with its link,
or every reason it runs.

A pull request run is found again only if its head has the same files as the
tested merge commit, which holds when the head contains its base. Keep pull
requests up to date with `dev` for their squash push to reuse them.

Skipped phases still report success, so the required checks pass:
`correctness (x64)` and `correctness (arm64)` aggregate the receipts of the
phases that ran (`ci_aggregate.py --reused`) and skip the aggregation when all
three were reused. A reused `cachegrind and paired timing (x64)` is skipped,
which counts as passing.

To let another workflow opt in (for example `platforms-macos.yml` or
`platforms-windows.yml`), add its groups to `GROUPS`, a tools job for its
runner, and a `reuse tested inputs` job with `WORKFLOW`, `GROUP_NAMES`,
`TOOLS_<ARCH>` and the marker upload, then skip each job when its output is
`true`. A non-Linux runner needs its own version script.
`tests/test_ci_reuse_tested_inputs.py` checks the wiring.

Limits: the tool versions come from a probe that runs before the jobs, so a
package published between the probe and a job's install is not in the key.
Markers last 14 days.

## Runner and tool contract


The matrix uses `ubuntu-24.04` and `ubuntu-24.04-arm`. GitHub documents the latter
as a standard ARM64 hosted runner. Availability and billing depend on repository
visibility and account policy; the owner must check that entitlement. This
workflow does not silently substitute emulation. The environment check verifies
`x86_64` or `aarch64` and records the runner image identifiers.
[GitHub hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)

Python 3.14.0 and Node 24.11.1 are exact patch pins for the test environment.
GitHub's Python manifest includes Ubuntu 24.04 distributions for both
architectures, and Node publishes both Linux distributions.
[Python distributions](https://github.com/actions/python-versions/blob/main/versions-manifest.json),
[Node release](https://nodejs.org/en/blog/release/v24.11.1/)

`scripts/ci_bootstrap.sh` runs only under GitHub Actions on Ubuntu 24.04. It
installs Clang/LLD/compiler-rt **22** from LLVM's official signed apt repository,
checking its documented primary signing-key fingerprint before configuring a
repository-scoped `signed-by` key. LLVM supports amd64 and arm64 packages.
Clang 18 is insufficient: its Wasm linker lacks `--no-growable-memory`, which
our default fixed-region build requires. The bootstrap checks that option.
[LLVM packages and signing key](https://apt.llvm.org/),
[LLVM 18 linker options](https://github.com/llvm/llvm-project/blob/release/18.x/lld/wasm/Options.td)

The LLVM major is fixed; apt package revisions and hosted VM images can change.
Their exact versions are recorded, not claimed immutable. The workflow pins each
external action to a full commit SHA and uses actions with a Node 24 runtime.
Wasmtime 51.0.0 is installed using the two Linux wheel SHA-256 hashes in
`scripts/ci_requirements.txt`; pip must refuse source builds or unmatched wheels.
[Wasmtime release metadata](https://pypi.org/pypi/wasmtime/51.0.0/json)

## Refresh platform evidence for one dev commit

After the push checks finish, use three manual workflows on the same
`dev` revision. Manual Linux runs execute every phase even when the push
reused results. Wait for the runs to finish before merging another change
to `dev`, since a push can cancel the Linux run.

```sh
git fetch origin dev
revision=$(git rev-parse origin/dev)
gh workflow run correctness.yml --ref dev
gh workflow run platforms-macos.yml --ref dev
gh workflow run platforms-windows.yml --ref dev
gh run list --commit "$revision" --event workflow_dispatch
```

Use the three run IDs from that list. From a clean checkout at
`$revision`, run the following with GitHub CLI access to Actions and
the project’s Python environment. Write the report outside the checkout.

```sh
python3 scripts/ci_host_evidence.py --linux "$linux_run" --macos "$macos_run" \
  --windows "$windows_run" > ../host-evidence.json
```

Use `python3 scripts/ci_host_evidence.py --discover` to select the newest
manual run on each host at the checked-out dev commit. A failed or pending
run stays visible even when an older run passed. The report separates
time waiting for a runner from execution time when timestamps are available.

The command downloads job logs and artifacts to temporary storage. Run it
within the 14-day artifact retention period. It checks the workflow results,
checkout commits and archive digests. It verifies Linux receipts against
local test discovery without executing tests, and checks macOS and Windows
JUnit results and corpus runs. If a Linux shard needs a retry, rerun the
entire Linux workflow so all its receipts have one attempt number.

Check the exit status and the JSON `ok` field. The report lists workflow
links, tool versions and exclusions by job. Review the skip reasons before
drawing conclusions about coverage. This covers Linux x86-64 and AArch64,
the two macOS shards and the full Windows x86-64 workflow. The separate
Windows ARM64 probe and any release qualification remain outside its scope.

The `installed_tools` section lists job IDs and exclusion reasons per test
on Linux x64, Linux arm64, macOS and Windows. The [installation tests](../../tests/test_local_install.py)
exercise the relocated compiler, workspace members, diagnostic pages and
migration walkthrough. The [package tests](../../tests/test_package_client.py)
cover offline registry updates, local dependency changes and import repair.
The repair test edits a native consumer, verifies that a failed build keeps
the previous executable usable, then rebuilds and runs the repaired program.

Check `installed_tools_complete` before claiming coverage across all four
hosts. It requires a valid report and exactly one passing result for each
listed test on each host. A skipped case or subtest appears as `skipped`
with its reasons and can coexist with `ok: true`. Record that limitation
when publishing results. An `absent` or `duplicate` result fails verification.
Other installation tests, including the optional Wasm debugger check,
retain their own exclusions in the job reports.

## Native server contract

[`server-contract.yml`](../../.github/workflows/server-contract.yml)
runs the shared `tests.test_server.ServerContract` cases on native Linux
and macOS for changes to the server runtime, launcher, core module,
fixtures or test suite. Each host must run every case without skips.
These checks cover behavior such as wakeups, deadlines and slot reuse.

For the [S3 macOS trial](../design/macos-server-decision.md), dispatch
`platforms-macos.yml` separately on the same revision to run both full
shards. For a separate capacity run, select the same revision in
the native server contract workflow and enable the `capacity` input.

```sh
gh workflow run server-contract.yml --ref BRANCH -f capacity=true
```

Record the run ID and verify its head SHA against the tested branch. Each
host runs the contract first. The optional [loopback exercise](../../tools/bench/server_capacity.py)
then tries 1,000, 5,000 and 10,000 clients in order on that runner. Each job
has 30 minutes including setup and artifact upload. Inspect both
`capacity-*` artifacts for completed stages, host limits and measured
resource use. Each stage rotates all peers in three groups. With each
group disconnected the remaining peers must answer, and the server's
descriptor count must drop by the size of the group. After each refill
every peer must answer and the original descriptor count must return.
On macOS the [descriptor probe](../../tests/support/server-fds.c)
counts the child process's open descriptors directly. The contract
checks this counter before the optional capacity trial. A failed
occupancy measurement still fails the job. The independent HTTP
trial can run after that failure and publish its own report.

Inspect each `churn` record alongside the total replacements. The
`reconnected` count tracks successful opens even during a partial refill.
Both times start at the first replacement attempt. The `reconnect_ms`
interval ends when all replacement sockets open. The `recovery_ms`
interval includes that time and ends when every peer has returned the
correct reply. It appears only after the descriptor count also passes.
Both measurements exclude descriptor probes and describe the whole
group, including the time spent by the client driver.
An unavailable or missing stage provides no evidence for
that size. Even a successful run describes the tested host and workload
only. The large occupancy sweep runs only on dispatch.

### Large Linux connection trial

Dispatch the Linux-only sweep on a GitHub-hosted runner with the branch under test.

```sh
gh workflow run server-contract.yml --ref BRANCH -f scale=true
```

The [launcher](../../scripts/ci_server_scale.sh) creates a disposable
Linux network namespace with only loopback active. It sets the test
process descriptor ceiling to 1,000,200 and drops privileges before
running the driver. This leaves the runner's other processes and network
settings unchanged.

The [driver](../../tools/bench/server_scale.py) opens TCP connections
to one Crank echo process over IPv4 loopback. It spreads clients across
loopback source addresses, budgeting at most a quarter of the usable
ephemeral ports per address. The driver reports bind and connect time
for each group of at most 25,000 new clients.
The stages request 10,000, 50,000, 100,000, 250,000, 500,000 and
1,000,000 simultaneous connections. Each stage keeps earlier clients
open and checks a tagged echo from every peer in bounded batches.
At the highest admitted stage, the driver keeps those same sockets
open for 60 seconds and repeats the full check with distinct tags.
At one million clients, three waves then replace 10,000 clients each.
They use disjoint client positions spaced 100 apart, including the first
and last. Each wave checks 1,024 surviving neighbors and exactly 990,006
server descriptors before refilling. It rechecks resource headroom,
reconnects from the original source addresses, then verifies a new tagged
reply from every client and exactly 1,000,006 server descriptors.

Check the final stage's `hold` and `churn` entries and clean shutdown.
For a passed million-client stage, `replaced` must be 30,000.
`release_check_ms` includes the resets, neighbor probe and descriptor check.
`reconnect_ms` covers the new clients only. Each wave's `echo_ms` covers
all one million clients after refill.

Compare host memory and socket samples before launch, after connecting,
after each echo sweep and after shutdown. The kernel counters include
other activity on the runner. Server and driver RSS cover only those
processes. Per-stage connection time covers just the new clients, while
echo time covers every occupied slot.

Read the `scale-linux-*` artifact. Count only passed stages with
`occupied` and `replies` equal to the requested size. A successful
workflow can report unavailable sizes. Inspect `limits` and the
per-batch headroom checks for the reason. The runner must have enough
open descriptors, file handles, epoll watches, ports and memory. The
driver leaves a memory reserve and observes connection tracking limits
when exposed. The test makes no system-wide configuration changes.

This measures connected sockets and echo correctness. Use the separate
HTTP and churn trials for service behavior. The client driver and server
share the same machine, so neither the peak nor the elapsed time predicts
a deployment limit.

### Persistent HTTP service

For relevant pull requests and dispatches, both hosts also run three
[HTTP trials](../../tools/bench/server_service.py) against the real
[JSON store](../../applications/http_service/README.md). Each trial
starts a fresh process and data directory on an ephemeral IPv4 loopback
port. The service uses the same native build as the application tests.
The trials exercise the experimental macOS adapter without changing
the supported platforms.

Twelve persistent connections each write a distinct value. During a
four-second window, eleven peers read their own item once per batch.
One peer pipelines 32 reads per batch, twice the per-turn request budget.
Clients start together and each skips missed 10 ms ticks independently.
Each peer must finish at least one correct batch in every one-second
interval. A stalled peer fails the run even when the total looks good.
The driver checks every reply byte. A batch that finishes after the
window counts toward verified replies and latency only.

For shutdown, one peer sends a PUT header and waits for 100 Continue.
The driver signals the service, observes all idle connections close,
then finishes the body and checks the final 201 reply and EOF. It
requires a clean exit and verifies all thirteen items through a second
service process using the same directory.

Each `service-*` artifact holds the host, tested SHA and per-trial
`report.json` data. Check for three passed trials on each host. Each
client reports completions by second and nearest-rank p50, p95, p99
and maximum batch latency in microseconds, including client scheduling.
Compare like pipeline depths within one host. Stop time runs from the
signal through process exit. The ordinary trials have 45 seconds each.

#### Progress beside a slow reader

A second scenario adds one slow reader to the twelve active peers.
It queues 256 reads of a 64,002-byte JSON value and a final PUT of
a unique marker. Once the first reply starts, the client leaves the
socket unread. Another connection must observe a 404 for the marker
both before and after the four-second traffic window. Every active peer
must still make progress in every interval. Between the two 404 checks,
a second active peer creates a distinct item before the timed reads and
the first peer verifies its value after them. The write acknowledgement
time in `active_put_us` and cross-peer check in `active_visible_before_drain`
stay separate from the timed read samples. The driver drains and
checks all 256 replies, checks the PUT acknowledgement, and reads back
the marker from the other connection. The same shutdown check follows.

The `backpressure` section of `crank.server-service.v2` records the
effective receive buffer size, per-window progress and latency, marker
observations, pause and drain times, and verified response bytes.
For each pipeline depth, `by_depth` gives the lowest batch count by a
single peer in one second and the highest individual peer p99. It also
gives `verified_batches` and the pooled p50, p95, p99 and maximum in
`batch_us`. Each verified batch contributes one latency sample regardless
of pipeline length. A late batch contributes to verified totals and
latency but cannot satisfy an interval's progress check. Compare the
pooled p99 with the worst peer p99 to spot a slow client hidden by peers
that complete more batches. The `worst_by_depth` summary identifies the
completed windows with the weakest progress, highest peer p99 and highest
pooled p99 (`max_window_p99_us`).

A peer can finish one batch early in one second and another late in the
next. Both seconds pass the progress check despite a gap of nearly two
seconds. Each client reports its longest interval without a completed
batch in `max_gap`, including time from the start and up to the end of
the window. The interval starts at `offset_us` from the window start and
lasts `us` microseconds. The summaries identify the peer and window for
the longest gap by depth. This includes client scheduling and pacing.

After shutdown a fresh process must read every original value, the
large value, each active write, every queued marker and the final PUT.
Check for 16 reopened items with one window or 30
with eight windows, and verify that every expected window passed.
The marker tests observable ordering. It cannot identify which kernel
buffer filled or establish a production capacity limit.

Relevant pull requests use one pressure window. For eight consecutive
windows with the same process, data directory and thirteen connections,
enable `sustained` on dispatch. This gives 32 seconds of paced reads
separated by drains. The HTTP step limit rises from four to nine minutes.

```sh
gh workflow run server-contract.yml --ref BRANCH -f sustained=true
```

#### HTTP turnover at full occupancy

Check the `turnover` section for 128 connections. A sustained run also
requires `extended_turnover` with 1,000 connections. Both scenarios keep
twelve persistent readers and replace the other connections in rotation.
Each reader and the replacement worker must finish a verified batch every
second. The replacement worker's `batch_us` includes closing through EOF,
connecting and verifying the first GET. Compare it separately from the
persistent readers' latencies in `by_depth`.

For both pressure and turnover, inspect `fairness_by_depth` after each
completed window. Readers are ordered by fewest batches completed inside
the windows, breaking ties by peer number. A `ratio_to_median` of 0.5
means that reader completed half the median total at its pipeline depth.
The lone depth-32 reader has no comparison, so its ratio is null.
`windows_below_median` counts windows where that reader fell below the
median for that window. Counts exclude late completions and replacements.
When readers hit every tick, compare `median_window_p99_us` for sustained
latency differences. It gives each window's batch p99 equal weight and
includes late completions. It is not a pooled p99.
These measures include client scheduling and can miss a slowdown
shared by every reader. They add no timing threshold to the progress check.

Equal totals can hide brief stalls. Each reader's `min_progress` identifies
its weakest second and window. Its `max_gap` locates the longest pause within
a window, even if it straddles a second boundary. Check `replacement_progress`
for the same measures on the replacement worker at its own pace. Ties keep
the earliest occurrence. Neither measure includes time between windows.

Over eight windows the extended trial must record `distinct_replaced` of
988, `idle_closed` of 999 and `reopened_items` of 13. Reusing the same
place increases `verified_replacements` without increasing distinct coverage.
The harness checks for 1,200 descriptors per process before this trial,
temporarily raising its soft limit if needed within the host's hard limit.
An insufficient limit marks the trial unavailable and fails the step.
The earlier trials remain in the artifact.

On Linux, `sustained` also requires `linux_turnover` at 10,000 connections.
The scale preflight checks memory, descriptor and epoll limits. The HTTP
trial uses one source address and budgets 22,800 ports and, when exposed,
connection tracking entries for 10,000 clients and up to 12,800 replacements.
The twelve persistent readers keep their 10 ms pace. Only this tier's
replacement worker uses a 2.5 ms tick.

Each of eight windows must show 10,000 HTTP replies in both
`verified_before` and `verified_after`. Check for 9,988 distinct replacements,
9,999 idle closures and 13 values read after restart. A resource shortage
marks the tier unavailable and fails the run. The separate `scale` option
measures the echo fixture, which does not exercise the HTTP application.

#### Longer HTTP turnover on hosted Linux

Dispatch this mode alone against a branch or tag containing the workflow.
It runs on a separate GitHub-hosted Ubuntu job. Leave `sustained`, `scale`,
`http_occupancy`, `http_readers` and `capacity` off.

```sh
gh workflow run server-contract.yml --ref BRANCH -f long_turnover=true
```

The smaller HTTP stages keep their eight windows. Inspect `long_turnover`
in the service artifact for 32 four-second windows on the same 10,000
connections with rotating slots. This gives 128 seconds of paced reads,
separated by occupancy checks. The replacement worker uses a 10 ms tick
to keep the same 12,800 replacement opportunities and 22,800-port budget.
Use `sustained` separately to test the faster 2.5 ms replacement pace.

Require a verified batch from every reader and the replacement worker
in every second, 10,000 replies at both edges of every window, all 9,988
rotating slots replaced, 9,999 idle sockets closed and 13 values read
after restart. Compare reader gaps and replacement progress separately.
The 18-minute HTTP timeout allows for checks and shutdown between stages.

#### Staged HTTP occupancy on hosted Linux

Dispatch `http_occupancy` alone to exercise one persistent HTTP service at
25,000, 50,000 and 100,000 simultaneous loopback connections. These are
trial targets. Use the artifact to determine which stages actually passed.

```sh
gh workflow run server-contract.yml --ref BRANCH -f http_occupancy=true
```

After the ordinary service checks, the sweep preflights each target in order
and runs the eligible prefix. It uses the Linux scale checks for descriptors,
epoll watches, memory, connection tracking and ports, then rechecks live
headroom before each group of 25,000 new connections. The listener binds to
`127.0.0.1` and clients spread across `127.1.0.0/16` without host configuration
changes. The [Linux launcher](../../scripts/ci_server_scale.sh) creates an
isolated loopback namespace and gives the HTTP trial a per-process hard limit
of 100,200 descriptors. It drops privileges before starting Python. The
runner's default hard limit of 65,536 prevented the [initial trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52640805969)
from progressing past 50,000 verified connections.

Inspect `report.json` in the `http-occupancy-linux` artifact. Each stage keeps
all earlier peers open. Require `verified_before` and `verified_after` equal
to `size`, with a complete GET response on every socket and a different key
on the second pass. During the four seconds between passes, twelve readers
must each complete a verified batch every second. The other peers stay
idle during that window. Use the separate turnover trials to measure churn.
At the highest admitted stage, check for `target - 1` idle closures, one
in-flight PUT completed during shutdown and 13 items recovered on restart.
A resource shortage records `unavailable` and fails the run. A failed
verification also fails the run. Earlier completed stages remain in the report.

#### Compare per-address HTTP admission

Run the [quota trial](../../tools/bench/server_http_quota.py) alone on
GitHub-hosted Linux.

```sh
gh workflow run server-contract.yml --ref BRANCH -f http_quota=true
```

The trial emits the HTTP service once and builds the same C with Clang
at `-O2` twice. Only the indexed build defines `UNI_SERVE_INDEXED_QUOTA`.
Each size (1,024 and 8,192 places) has four pairs. The scan starts each
odd pair and the index starts each even pair. Each run uses a fresh
loopback listener and store. Connections rotate through 32 IPv4 loopback
addresses with a limit of exactly 32 or 256 clients per address. The
ordinary occupancy trials use a table-wide limit and skip counting.

In the `http-quota-linux` artifact require a passed report, 16 passed
runs, every socket verified, one in-flight PUT drained, the other
connections closed and 13 items recovered after restart. Each comparison
reports differences (indexed minus scan) and their medians by first arm.
`fill_ms` spans opening the connections. A completed connect can still
be in the accept queue. `verified_ms` includes the live resource check,
fill, seeding the store and a complete GET on every socket.
`verified_server_cpu_ms` covers the service main thread over that same
interval when available. `rss_bytes` compares the post-verification
snapshots. Compare both run orders and the [table storage cost](../reference/server.md)
before considering a change of default. The paired fill trial does not
test maximum throughput, address churn or shared-port operation.

##### Address index results on Linux

All 16 runs of [the #506 trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52892575955)
at `2f3dd9a3e` passed on an AMD EPYC 7763. Each row gives the median
of four within-pair differences, indexed minus scan. A negative time
means the index finished sooner. RSS is the observed difference after
verification, which can differ from the index allocation.

| Places | Fill | Through verification | Faster through verification | RSS |
| ---: | ---: | ---: | ---: | ---: |
| 1,024 | −6.49 ms | −9.18 ms | 3 of 4 | +8 KiB |
| 8,192 | +21.35 ms | +19.11 ms | 2 of 4 | +214 KiB |

At 8,192 places the coarse service CPU counter during fill fell by
20–80 ms in every pair. Through verification, the driver consumed
99.0–99.3% of one core. The elapsed differences ranged from −41.55 to
+63.93 ms and tracked driver CPU differences to within 0.5 ms.
Only one pair at 1,024 and none at 8,192 had complete service CPU
readings through verification. Keep the scan as the default. Repeat
with a service readiness check before sampling, more driver headroom,
different address counts and repeated connection replacement.

#### More active readers at fixed HTTP occupancy

Dispatch `http_readers` on hosted Linux with the other trials off. The
trial requires all 100,000 persistent sockets and by default runs one
four-second window each with 64, 256 and 1,024 active readers. The
cohorts are evenly spaced across the connection list. Each larger cohort
includes all the earlier readers.

```sh
gh workflow run server-contract.yml --ref BRANCH -f http_readers=true
```

Set `reader_windows=8` to repeat each cohort eight times before adding
more readers. This gives 24 windows and 96 seconds of paced reads on
the same service and sockets. Occupancy checks separate the windows.

```sh
gh workflow run server-contract.yml --ref BRANCH -f http_readers=true -f reader_windows=8
```

To vary the number of load generators while keeping one service,
[compare one and two drivers](#compare-one-and-two-http-drivers).

For a service process comparison, set `reader_shards=2` or `reader_shards=4`
with `http_readers=true` and leave `reader_windows=1`. The same driver
runs the single service first, then splits the same total connections
and paced readers across independent loopback ports and stores. Each
process must pass occupancy, progress, shutdown and restart checks.
The OS schedules the processes. Interpret latency alongside driver CPU
time and summed RSS. Fixed run order, shared CPU time and repeated memory
budgets limit comparisons. This trial cannot measure shared-port scaling.

To balance the run order, also set `reader_pairs=2` or `reader_pairs=4`:

```sh
gh workflow run server-contract.yml --ref BRANCH -f http_readers=true -f reader_shards=2 -f reader_pairs=4
```

Each pair runs one service process and the sharded set in turn, never
together. Odd pairs start with the single process and even pairs with the
shards. Every run starts fresh processes, opens all 100,000 connections and
measures one window with 1,024 readers. The smaller cohorts are left out.
All pairs share the same 600-second deadline as the other reader trials.

`comparison.metrics` gives the minimum, median and maximum across runs for
latency, skipped ticks, replies, CPU time and RSS. `difference` is sharded
minus single within each pair, and `pairs_lower` and `pairs_higher` count its
sign. Percentiles are computed per run and not pooled. Compare the two values
in `median_difference_by_first`: a large gap means run order or host noise
still matters. A failed or timed out trial keeps the summary of its completed
pairs, so check the report `status`, `completed_pairs` and `balanced_order`
before using it. There is no pass threshold, and four pairs do not establish
statistical significance.

Read `comparison.conclusion` alongside the raw pairs. A driver using at
least 90% of a core that delivers every tick gets a caution. For older
reports without send timing, a missed send with every exchange shorter
than half a tick points to driver or host delay. Longer exchanges leave
the cause uncertain. Either shortfall makes the comparison inconclusive. The [first two pairs](https://github.com/CristianNichifor/crank-lang/actions/runs/52665964712)
missed 59 and 0 ticks in the first order and 1 and 15 in the reverse
order. Maximum exchange latency stayed below 3.5 ms against a 50 ms tick.
Neither pair establishes server saturation.

Each new window records `send_schedule`. Lateness starts at the scheduled
tick and ends at the actual send. Reply latency starts at that send.
`late_send_ticks`, `exchange_ticks` and `unsent_final_ticks` partition
missed ticks across late starts, outstanding exchanges and the end of
the measurement window. The pair verdict names the measured cause as
`late_sends`, `outstanding_exchange` or `unsent_final_only`. When several
causes occur, `mixed_shortfall` records that combination. Any of these
outcomes excludes the pair from latency comparisons.

For verified replies, `paced.latency_us` includes the delay before
sending. Each sample adds the lateness of that send to its own exchange
time before computing percentiles. An early send contributes zero
lateness. Skipped sends have no reply sample. Among all replies at or
above this p99 (including ties), `tail_send_delay_longer` counts those
where more time passed waiting to send than exchanging bytes. Divide by
`tail_replies` for the share. A long exchange can still include a late
read by the driver.

The paired report compares `paced_p99_us` and
`paced_tail_send_delay_longer_share` when both sides measured them.
A `paced_p99_reversal` caution means that adding send delay reversed
the p99 ordering in at least one usable pair. The primary metric remains
send-to-reply latency. Neither ordering establishes server saturation.

This uses the isolated HTTP launcher and the same descriptor ceiling.
It checks epoll room for the server and driver together, rechecks live
headroom per 25,000 new connections and again before each window. One
event loop staggers depth-one GETs at 50 ms intervals. A reader skips
missed ticks and checks each reply against the requested item. All 100,000
sockets must answer GETs on both sides of every window. The same shutdown
and restart checks apply as in the occupancy trial.

Open `stages[0].windows` in the `http-readers-linux` artifact, or the same
field of each run's stage when pairs are repeated. Each reader must finish
a correct reply in every second. `fairness` compares the
minimum, median and maximum in-window totals across readers. Compare
`minimum_to_median` with `replies_per_second` since a uniform slowdown
can leave that ratio unchanged. `skipped_ticks` counts unsent requests
and `late_replies` counts completions after the window. `verified_replies`
and `latency_us` include any such late completions. The latter
reports p50, p95, p99 and maximum from send through complete verification,
including driver scheduling. Compare the driver and server CPU and memory
snapshots to interpret these paced measurements. The trial does not
estimate maximum throughput.

Each window has a `number` within its cohort. Check `verified_before`
and `verified_after` for 100,000 responses each. Use `resources` to see
CPU time and net changes in RSS and descriptors for the server and driver
between the two snapshots around paced reads. These exclude the full
occupancy checks. A failed window retains earlier results and prevents
the cohort from receiving a completed summary.

Compare completed groups in `stages[0].cohorts`. `median_window_p99_us`
gives each window equal weight. `worst_p99` and `lowest_fairness` identify
the windows to inspect, keeping the earliest tie. The summary adds CPU
times across windows. `max_observed_rss_bytes` is the maximum across the
before and after snapshots and can miss peaks between them.

##### Separate connection setup, driver delays and service work

Use the single-process sweep first. Compare 64, 256 and 1,024 readers
at the same occupancy. Then use alternating pairs to check whether a
difference at 1,024 readers holds in both orders.

1. Inspect stage `admission` alongside `tranches`. It sums bind, connect,
   elapsed and CPU times for the connection batches. The server CPU figure
   covers the target process during each batch. Seeding and occupancy
   probes run separately. The accept loop can still finish work after
   connect returns.
2. Check `tasks` on each window. The driver and each server have separate
   Linux main-thread CPU time, runnable wait and scheduling counts from
   `/proc/PID/schedstat`. These readings bracket the event loop, including
   its 100 ms lead-in and final drain. They exclude the descriptor walks
   in `resources`, occupancy probes and report processing. Missing or
   decreasing counters stay unmeasured. Two lifetime zeros for runnable
   wait leave `runqueue_ms` unknown. High runnable wait on either side
   points to host scheduling pressure.
3. Compare `send_schedule` with `outstanding`. The latter measures how
   many GETs were between send start and verified reply at each instant.
   Its mean and p95 weight time, including idle periods. It also reports
   the maximum and idle fraction. Exchanges stop counting at the window
   edge even when verification finishes later. The driver retains start
   offsets for this calculation and discards them before publishing.
4. Read `median_window_costs` per cohort or `comparison.metrics` for
   pairs. Compare `median_window_p95_us` and
   `median_window_replies_per_second` across cohorts. Each shard keeps
   separate skipped tick and late reply counts.
   CPU microseconds per verified reply include late replies.
   Compare summed server CPU with `busiest_server_cpu_ms` to spot a
   disproportionately busy shard. Server totals require all shards.
   Aggregate metrics require measurements across every window or pair.

If sends fall behind while outstanding depth stays low, inspect driver
CPU and runnable wait first. If sends stay on time while depth, p95
latency and service CPU rise together, investigate service queueing.
Outstanding requests also include replies waiting for the driver to
read them. These figures cannot isolate time in an internal server queue.
Check response counts and run order before drawing conclusions.

##### Compare one and two HTTP drivers

Use the [driver comparison](../../tools/bench/server_http_drivers.py)
when the single loop may be limiting the offered load. Leave
`reader_shards` and `reader_pairs` at 1.

```sh
gh workflow run server-contract.yml --ref BRANCH -f http_readers=true -f reader_windows=drivers
```

The service, port, store and 100,000 connections stay open. Each cohort
of 64, 256 and 1,024 readers runs four four-second windows with one,
two, two and one generator processes in that order. Each process has
its own event loop. Two drivers split alternate readers while preserving
their original sockets, request sequence and positions in the global
50 ms schedule. All drivers signal readiness before receiving the same
start time. They return samples after all drivers finish timing.

In the `http-readers-linux` artifact look for `crank.http-reader-drivers.v1`.
Require a passed report, 12 passed windows, 100,000 verified replies
before and after each window, 99,999 idle closures and 13 recovered
items. An interrupted run retains completed comparisons and window
failure details. Inspect `stages[0].comparisons` for both orders. Each
pair reports `two_minus_one` and the cohort gives the range and median
of those differences. A missing scheduler counter stays unmeasured.

- `driver_headroom_pct` is the percentage of one four-second CPU budget
  left on the busiest generator. It includes the cost of scheduling
  readers and draining replies, so the budget can go negative. Process
  startup and result transfer are excluded. Compare runnable wait and
  send delay too. CPU time alone cannot establish spare capacity.
- `driver_rss_bytes` sums generator snapshots before returning results.
  Shared pages can count twice. The coordinator is excluded.
  `server_task_cpu_ms` covers the service main thread from the common
  start announcement through the final driver finish message.
- Check `fewer_skips_in_both_orders` and `all_sends_with_two_drivers`
  against the actual counts. Fewer misses and lower send delay with two
  drivers point to generator pressure. Compare exchange and paced p95
  only at matched delivery. Even two complete pairs establish delivery
  at that pace only. Repeat on another host before inferring a service
  limit. The address index and service admission policy stay unchanged.

For repeats after #532, inspect each window's `generators[].schedule`.
The driver records the clock immediately after each timed sleep and
keeps attempt timestamps until the coordinator checks the results.
This adds one clock read per sleep and temporary storage to both arms.
Compare arms within the same run. Older reports lack these measurements.

- `timer_late_us` measures delay from due time to resuming after sleep,
  clipped at zero. It includes event loop and host scheduling. For
  attempts already due before sleeping, inspect `entry_late_us` instead.
  `pre_send_us` measures the remaining time until the send decision.
  All three include attempts that reached the cutoff without sending.
- Each assigned tick must have a verified reply or be counted once in
  `late_send_ticks`, `exchange_ticks` or `unsent_final_ticks`. The driver
  comparison counts ticks during outstanding exchanges directly, ending
  at the window boundary. Late replies still count as verified.
- `final_by_cutoff` splits unsent ticks by where the driver first saw
  the window end. Check `already_late` on entry, `timer` on waking and
  `after_resume` at the send decision. One attempt can miss several ticks.
  `cutoff_overrun_us` measures the excess past the window end per such
  attempt. In each pair, compare `max_driver_timer_late_p95_us` with
  `max_driver_pre_send_p95_us` and runnable wait. These are the highest
  individual driver p95s and are omitted without a sample on every driver.

[The #532 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/53030165230)
at `352d3da49` passed all 12 windows on one Linux EPYC 9V74 host with
four available CPUs. All 100,000 sockets passed both checks per window,
99,999 idle sockets closed and the restart recovered all 13 items.
Missed sends below are counts per four-second window in execution order.
Every miss was a final send that fell outside the window.

| Readers | Scheduled per window | One driver | Two drivers | One driver |
| ---: | ---: | ---: | ---: | ---: |
| 64 | 5,120 | 0 | 0, 0 | 0 |
| 256 | 20,480 | 0 | 2, 1 | 1 |
| 1,024 | 81,920 | 0 | 5, 2 | 0 |

At 1,024 readers one driver verified all 81,920 replies in each trial,
one after each window (20,479.75 in-window replies/s). Two drivers
raised CPU headroom on the busiest generator from 7.4–7.5% to
40.6–48.5%, but p95 send delay rose from 0.275–0.312 ms to
1.042–1.048 ms. Keep one driver as the baseline and two as a diagnostic.
Delivery differed, so leave service policy unchanged and repeat on
another host before comparing response latency or inferring saturation.

The hosted driver comparison also writes `attribution.json`. Inspect
`windows[].boundaries` in its first report. Each row groups readers by
time remaining at their last scheduled opportunity, in increasing bands
ending at 250 µs, 500 µs, 1 ms, 2 ms and 50 ms. The upper endpoint
`through_ns` is inclusive. Empty bands are omitted. Global phases stay
the same across driver counts.

For example, the last of 1,024 readers has 48,829 ns left. A send
decision 50 µs late would miss its final tick. The same delay earlier
in the run would cross the corresponding 50 ms boundary but still send.
Compare `earlier_crossings` with `earlier_sent` within each band. A
crossing counts once per earlier send decision at or past the boundary.
These are observed sends. No additional opportunities are credited or
discarded. The strict denominator remains four seconds.

- `final_attempts` counts readers reaching the last scheduled opportunity
  directly. `final_decision_late_us` includes those attempts even if
  the send decision reached cutoff. Early decisions contribute zero.
- `sent` counts final sends. Add the three missed-tick fields to recover
  the reader count in the band. If an earlier send or exchange prevented
  a final attempt, it contributes a miss without a final timing sample.
- Each client's `edge` in `report.json` retains signed nanoseconds from
  its last attempted due time to entry, resumption and send decision.
  `ticks_before_final` measures the distance from that due time to the
  last scheduled tick. All accounting uses existing timestamps after
  the drivers stop. These delays include host and event loop effects.

##### HTTP timer results at 100,000 connections

To replay the comparison locally, download the two driver reports and
pass their paths to the [offline reader](../../tools/bench/server_http_attribution.py).
It checks the original timing windows and stored comparisons before
counting missed ticks. Reports without `edge` records leave ambiguous
tick positions unresolved.

```sh
python3 -m tools.bench.server_http_attribution xeon/report.json epyc/report.json
```

The [Xeon 6975P-C run](https://github.com/CristianNichifor/crank-lang/actions/runs/53267089771)
and [EPYC 9V45 repeat](https://github.com/CristianNichifor/crank-lang/actions/runs/53267417006)
used #596 (`b0c288a1a`) on Linux with four available CPUs each.
All 24 windows passed the 100,000-socket checks before and after timing.
Each run closed 99,999 idle sockets and recovered all 13 items on restart.
The table shows missed sends per four-second window in execution order.

| Host | Readers | Scheduled per window | One driver | Two drivers | One driver |
| --- | ---: | ---: | ---: | ---: | ---: |
| Xeon | 64 | 5,120 | 0 | 0, 0 | 0 |
| Xeon | 256 | 20,480 | 4 | 3, 3 | 1 |
| Xeon | 1,024 | 81,920 | 3 | 15, 18 | 11 |
| EPYC | 64 | 5,120 | 0 | 0, 1 | 1 |
| EPYC | 256 | 20,480 | 4 | 0, 1 | 0 |
| EPYC | 1,024 | 81,920 | 0 | 5, 1 | 0 |

Both hosts sent all 424,704 requests scheduled on the first 79 ticks
per reader. Of 5,376 final ticks per host, the Xeon missed 58 and the
EPYC missed 13. Every miss was due within the last 1.075 ms, and the
driver resumed from sleep at or after the cutoff. The EPYC also verified
nine replies after the window. Those requests counted as sent.

At 1,024 readers the highest driver p95 in each window ranged from
1.039 to 1.066 ms for timer delay and 0.441 to 0.696 µs from resumption
or entry to the send decision. Two drivers missed more sends in both
orders on both hosts. Keep one driver as the baseline. Retain the strict
four-second count and report final ticks separately by time remaining
at their scheduled send. No tick was lost to an outstanding exchange.
These loopback trials leave the service's sustained capacity unknown.

A [third Linux trial on the same revision](https://github.com/CristianNichifor/crank-lang/actions/runs/53278166986)
on an EPYC 9V74 passed all 12 windows, drain and recovery. Of 430,080
scheduled sends, 13 missed the final tick when the timer resumed at or
after cutoff. All 13 were due within the last 782 µs. The drivers verified
430,059 replies inside the four-second windows and eight more afterward.
At 1,024 readers the one, two, two and one driver windows missed 0, 0,
3 and 1 sends respectively. The first pair tied, so the earlier advantage
for one driver did not repeat in every pair.

The [#604 Xeon 8573C repeat](https://github.com/CristianNichifor/crank-lang/actions/runs/53313529386)
passed all 12 windows, drain and recovery. Of 430,080 scheduled requests,
430,034 replies arrived in time and 21 arrived late. All 25 missed sends
came from final timers resuming at or after cutoff. All 424,704 earlier
requests were sent.

At 1,024 readers, two drivers reduced the busiest timer p95 from
2.27–4.40 ms to 1.05 ms. Yet in the last millisecond of each earlier
50 ms interval, more send decisions crossed the next boundary with two
drivers in both orders (549 to 749 and 527 to 674 out of 1,580). Those
sends still counted. Final misses fell from five to zero in one order
and rose from five to six in the other. Keep one driver as the baseline
and compare the same timing bands in both orders.

##### Reader results at 100,000 connections

[The #507 sweep](https://github.com/CristianNichifor/crank-lang/actions/runs/52895767876)
at `bcc53a7e8` used one service on an AMD EPYC 9V74. All 100,000 sockets
passed the GET checks before and after each four-second window. Shutdown
closed 99,999 idle sockets and the restarted service returned all 13 items.
The trial used a table-wide address limit. It did not exercise the index.

| Active readers | In-window replies/s | Missed sends | Send-to-reply p95 | Scheduled-to-reply p95 | Outstanding p95 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 64 | 1,279.75 | 0 | 0.119 ms | 1.089 ms | 1 |
| 256 | 5,119.75 | 0 | 0.254 ms | 1.275 ms | 5 |
| 1,024 | 19,742.50 | 2,872 | 21.019 ms | 46.285 ms | 378 |

With 1,024 readers, 79,048 of 81,920 scheduled requests received
verified replies, including 78 after the window. Of the 2,872 missed
sends, 2,758 fell during outstanding exchanges and 114 at the end of
the window. The driver used 97.8% of one core and the service used
40.1% over the interval recorded in `tasks`. In 549 of 791 replies at
or above the paced p99, the delay before sending exceeded the exchange
time. Repeat with spare driver capacity before attributing the slowdown
to the service. This single window per cohort and the
[earlier eight-window trial](../status/production-readiness.md#task-grain-and-http-progress)
were separate measurements on different revisions.

## macOS and Windows

`.github/workflows/platforms-macos.yml` and `platforms-windows.yml` build
and test Crank on the free GitHub-hosted `macos-latest` and `windows-latest`
runners. One workflow per OS, so each run ends and shows its logs on its
own. Run the [native cross-link preflight](native-cross.md) on Linux to
catch target and linker errors before scheduling a hosted run.

Windows runs one focused platform job on pull requests. It includes
Windows-specific modules, the IOCP and native worker tests, changed unit
modules, tests affected by platform exclusions, and additional suites for
native or network changes. It also runs the byte-equality smoke fixture
and changed pass fixtures with tests on all four engines. The
[`selection.json` producer](../../scripts/ci_windows_focus.py) records
the unit files and fixtures selected for that run. The separate Windows
ARM64 job exercises the scoped worker team.

The [Windows SQLite job](../../.github/workflows/sqlite-windows-probe.yml)
checks the SDK and system DLL with a C probe, then builds and runs the
Crank store and documentation index. To repeat the job in a Visual Studio
x64 developer PowerShell with LLVM on PATH, run

```powershell
$env:VSLANG = '1033'
python -m scripts.ci_windows_sqlite --applications --output "$env:TEMP\sqlite-probe"
```

Check `report.json` for the SDK and runtime versions and `applications.json`
for application test results. The Unix sanitizer case runs separately.

Before a pull request, push the branch as `windows/NAME`: `windows-before-pr.yml` runs
the same focused job against the merge base with `dev`.

At 02:43 UTC and on manual dispatch, Windows runs all four unit shards
and the entire pass corpus. Use a manual run for broad platform changes
before a release. Neither desktop workflow repeats the full suite on
every push to `dev`. Scheduled runs test the default branch. For an
unmerged batch, select the desired branch in the manual dispatch.

macOS runs nightly at 02:17 UTC and on manual dispatch. Two jobs each
run half the unit suite and half the pass corpus on one runner, one job
after the other: when both were asked for at once, GitHub had a runner for
one and cancelled the other after 15 minutes. The unit
shard uses the test path checksum. The corpus shard takes alternating
files from the sorted list of pass files with tests. Both use zero-based
shard numbers. A unit failure still lets the corpus run and the other
job finish. Each macOS job has a 60-minute limit and uploads
`outputs/platform/junit.xml` and `outputs/platform/corpus.log` together
in its own artifact, retained for 14 days.

- `units (OS)`: the unit suite through pytest-xdist on all runner cores
  (`python -m pytest -n auto -rfEs tests`); pytest and its plugins come from
  `scripts/ci_platform_requirements.txt`, hash-pinned.
- `corpus (OS)`: `scripts/ci_platform_corpus.py` runs `crank test FILE` over
  every `tests/pass` file that has tests. Windows runs each backend
  separately and requires four results per file. macOS runs `--backend all`
  and `--backend direct-wasm`.

Both use bash on Windows too. macOS takes LLVM and lld from Homebrew, since
Apple Clang has no wasm32 target or wasm-ld; Windows uses the LLVM the image
ships in `C:\Program Files\LLVM\bin`, whose Clang targets MSVC. These jobs
are not required checks.

Windows runs each native test in a fresh Python subprocess that loads
the DLL. A timeout or trap ends only that child. Checked multiplication
and index aliasing tests also isolate each call to a native export. They
require a runtime trap report before accepting a Windows exception as an
expected trap. Export tests for buffers, collections, text and arithmetic
run a sequence of calls in one child. Calls share module state until the
child exits and Windows releases the DLL for cleanup. The corpus requires
native results alongside interpreter, Clang Wasm and Direct Wasm results.

Windows freestanding builds check the COFF object with `llvm-nm` and
`llvm-objdump`. Arm64 atomic lowering tests use Clang without system headers.
The Wasm differential runner sends vectors to Node through standard input
to avoid the Windows command line length limit. Documentation tests resolve
their temporary directory before mapping diagnostic paths back to the
original document, including when Windows supplies an 8.3 path.

The unit suite records its remaining exclusions in `PLATFORM_GAPS` in
`tests/conftest.py`. Known Windows gaps include the following.

- The file size, descriptor and core dump limits use POSIX `resource` and
  `preexec_fn`. Tests specific to POSIX fork and signal handling still
  require a host with `os.fork`.
- Native tests on MSVC targets use a structured exception handler for stack
  overflow. Windows runs native process and
  interpreter tests with a real child executable, including binary capture,
  path selection and explicit process permission. `tests/test_process.py`
  exercises argument rollback and closed standard streams on both platforms.
  The Windows tests use Python children and inject Win32 capture failures.
  POSIX keeps the shell signal and descriptor checks.
- Most failures had one cause: the native back end passed ELF options
  (`-fPIC`, `-fPIE`, `-lm`, `ld.lld`) that Clang for
  `x86_64-pc-windows-msvc` rejects. `NativeTarget` in
  `crank_lang/backends/c/native_build.py` now picks the options per object
  format, and on Windows a build links `program.exe` with lld-link. The DLL
  link explicitly exports entry points. Explicit thin and full LTO builds
  use `lld-link` on Windows. The default LTO selection is unchanged.
  The standard programs, log summary and configuration checker use the
  target executable name for both builds and runs. The C reference ports
  use binary standard streams on Windows so byte comparisons include every
  line ending and embedded byte. The standard programs also run the Rust,
  Go and Zig ports when their toolchains are installed.
- Windows foreign object tests exercise COFF and the MSVC binding layout.
  LeakSanitizer and the GDB line table check require different hosts.
  Windows directory probes use the Node adapter on the first unit shard.
  The job requires each named case to pass, including the KV tests that
  create and read a store on both Wasm backends.
- On the Windows runner, `sh` and `make` start WSL and `gh` has no token.
  Some suites need Go and Zig. The native numeric intrinsics sanitizer test
  still relies on POSIX fork and signal handling.

Git keeps tracked `.crk` files at LF on every platform. The SBOM and semantic
dependency tests write LF and CRLF fixtures as explicit bytes. Both suites
check the exact on-disk digests. Source spans use decoded text, so a change
from LF to CRLF changes the manifest key while preserving import positions.

The `WINDOWS_*` names in `tests/conftest.py` hold these causes; the unit job
runs as four shards (`PLATFORM_UNIT_SHARD`).

The macOS jobs cover the following cases and exclusions.

- Native macOS builds accept matching arm64 or x86_64 Mach-O objects and
  regular archives. `tests/test_macho_objects.py` builds and runs a native
  executable with each input and checks its link receipt. `--link-library c`
  uses the SDK's `libSystem.tbd`. Linux-specific ELF symbol and linker checks
  still require a Linux host.
- Explicit `--native-lto thin` and `--native-lto full` use `ld64.lld` on macOS.
  Automatic release builds keep the system linker and compile one C unit.
  Tests specific to the ELF linker still need an ELF host.
- Mach-O debug maps (`N_OSO`) name published objects for LLDB. The
  [library install name](calling-crank.md) identifies the published dylib.
  These paths change when the output moves. Compare native bytes and
  output digests at the same destination. Staged link receipts use
  published paths for both new and reused objects.
- The [SQLite workflow](../../.github/workflows/sqlite-macos.yml) also runs the
  [store](../../applications/sqlite_store/README.md) and [documentation index](../../applications/doc_site/README.md#persistent-page-index)
  tests on a real macOS runner. It requires the native cases to run without skips.
  They compare both link receipts with the SDK stub, exercise busy transactions,
  cleanup and rollback, and check the missing-library diagnostic. The site
  generator remains independent of the optional index.
- Both macOS jobs build the [Node directory adapter](../../HOST-ABI.md#node-directory-support-on-macos-and-windows)
  with Apple Clang and the headers from the selected Node installation.
  They load the binary before setting `CRANK_NODE_DIR_ADDON` for the
  remaining steps. This enables descriptor-relative directory tests on
  both Wasm backends. Without the adapter, the Node host on macOS supports
  single file names under `Host.files` and lacks nested path and held
  directory operations.
- Some tests require Linux interfaces such as `linux/perf_event.h` and
  `os.sched_getaffinity`. Others need GNU GCC (the macOS `gcc` command runs
  Apple Clang), Go or Zig.

Remove an entry in the same change that makes it pass.

## Local checks

Before a push, run the quick check, about three minutes on 8 processes:

```sh
python3 scripts/preflight.py --quick          # against origin/dev; --base REF, --jobs N, --budget SECONDS
python3 scripts/preflight.py --quick --list   # print the choice, run nothing
```

It checks formatting and runs every changed unit test module, every module of
up to 5 seconds, and the slow ones most related to the change until the budget
is spent. It lists the related modules it leaves to CI. It is a filter: CI
still runs every test, the corpus and ARM64, and stays the gate.

`scripts/test_selection.py` makes the choice. A module is related when its
imports, the files it names or the Crank modules of its programs lead to a
changed file. Because every compiler test leads to nearly every compiler
module, near uses and rarely used files count more, and fast modules run
without any relation at all.

Replayed at the default budget on 31 merged pull requests, with the tests each
one changed hidden from the selection, it picked 54 of the 58 existing modules
they changed, 22 of the 26 slow ones among them. Of the 11 modules that failed
in ten failed CI runs it picked 8. The weights were chosen on the same data, so
expect somewhat less.

`scripts/unit_times.json` lists only the slow modules, and the single tests of more
than 5 seconds. CI divides its unit shards by the same file. A new module counts as
fast until measured, and a stale entry can only waste time or leave a slow
module to CI. When the times no longer fit, the `correctness` jobs say so in a
notice; that never fails a run. The x64 jobs end last, so the file holds x64
times. One runner can be 1.8 times as slow as another, so refresh the file from
the unit receipts of about six runs, of which it takes the median of each test:

```sh
gh run download RUN --pattern 'correctness-units-*-x64-*' --dir DIR/RUN   # for each run
python3 scripts/test_selection.py --refresh DIR
```

The full serial command remains:

```sh
./crank verify
```

For debugging a specific phase:

```sh
./crank verify --phase units
./crank verify --phase corpus
python3 scripts/check_wasmtime.py --output-dir outputs/wasmtime-local
```

To reproduce an individual shard locally, pass its zero-based index and fixed
shard count:

```sh
./crank verify --phase units --shard-index 0 --shard-count 48
./crank verify --phase corpus --shard-index 0 --shard-count 24
```

The default commands above still run the complete unsharded local phase.

Each partial phase or shard writes its evidence to its own directory, such as
`outputs/conformance/units-shard-0-of-48/`, so phases and shards can run
concurrently in one checkout. The complete serial gate keeps
`outputs/conformance/`; CI runs `scripts/ci_verify.py units --shard-index 0 6 12 18
24 30 36 42 --shard-count 48`, which writes the same per-shard directories. To run all unit and corpus
shards at once and validate their union with the aggregate's inventory checks:

```sh
./crank verify --parallel [--phase units|corpus] [--jobs N]
```

The summary is written to `outputs/conformance/parallel-<phase>.json`; each
shard's log is `verify.log` in its directory. A successful partial phase is not
a full-gate pass, and the Wasmtime phase still runs separately. Run sanitizer
checks outside ptrace.

## Logs and reruns

Outer phase stdout/stderr stream to the console and durable log files, with a
heartbeat while a nested command is quiet. Unit output is buffered until its
subprocess finishes and retained in `unit.stdout.log` and `unit.stderr.log`,
including partial output on timeout. A heartbeat does not mean a test passed.

Artifacts are separated by architecture, phase, shard, workflow run and attempt.
Download all artifacts from a single attempt when investigating a result. Rerun
**all jobs** after a failure: the aggregator deliberately rejects mixed-attempt
evidence from a failed-jobs-only rerun. No fallback to an earlier successful
artifact is allowed.

Compare workflow/job start and completion times after both architecture checks
pass. Report queue/setup/phase/aggregation costs separately where available.
Correctness CI timings are operational observations, not language runtime
benchmarks. Further sharding should target the measured critical path and retain
complete module or fixture boundaries and coverage accounting.

## Permissions and limits

Workflows use `contents: read` (plus the Actions read access of `reuse tested inputs`),
GitHub-hosted runners and checkouts without
persisted credentials. They do not publish packages or deploy the project.
External actions remain pinned to full commit SHAs. Correctness CI does not
restore generated Crank artifacts from previous runs.

Each phase job has a 90-minute ceiling. Unit and corpus subprocesses have
2400-second outer deadlines; Wasmtime has 1200 seconds. CI retains
`UNI_UNIT_TEST_TIMEOUT_SECONDS=1800`; the local default is 600, and invalid values
outside 60–3600 remain rejected. Environment validation rejects traced execution
before running leak checks. Artifacts are retained for 14 days.

The preceding serial workflow passed on both native runner architectures in
[PR #7's run](https://github.com/CristianNichifor/crank-lang/actions/runs/47809877821).
That evidence establishes the preceding revision, not this new parallel workflow.

### Compiler session diagnostics

The manual **emitted C benchmark** workflow accepts `mode=profile`. This runs a
bounded 10,000-line/40-module `cProfile` diagnostic for cold, unchanged, and
leaf-body-edit requests, with a 300-second execution limit. Each request must
match a fresh compile's complete IR and emitted C bundle before its profile is
accepted. Evidence includes source pins, compiler identity, reuse counters, and
per-function cumulative/self times. The profiler adds overhead: these artifacts
attribute costs and must not be reported as benchmark timings.

Use the default `mode=benchmark` for the paired timing protocol. Neither mode
runs automatically on pull requests.

### KV timing control

The **private edit evidence** workflow runs KV controls on Linux x64 and
ARM64 for pull requests that touch the compiler paths listed in the workflow.
Each host compares the PR merge commit with its first parent, then runs the
merge commit on both sides. Each trial reverses launch order on alternate
rounds and checks fresh answers before reporting a result. To repeat both
controls manually, select the revision to investigate and enable `kv_control`.

Compare the median and range of six paired changes per request. A similar
spread in the same-revision run is a reason to repeat the measurement.
The two experiments run sequentially, so subtracting one result from the
other would assume the host load stayed constant. The separate paired PR job
still checks two matched rounds across five projects on x64.

### Competitor benchmarks

[Benchmark competitors](../../.github/workflows/benchmark-competitors.yml)
runs on manual dispatch, pushes to `bench/**` and PRs to `dev` that
change the paths listed in the workflow. These include the ports,
application sources, oracles, drivers, host adapters and setup scripts.
Each program runs at **small, medium and large** sizes with the same
inputs across **seven native implementations** (Crank, C, Rust, Go, Zig,
Blood and Goose) and **two Crank Wasm backends** (Clang Wasm and Direct
Wasm). A complete comparison requires **351 timing cells** across 13
programs. A cell contains repeated timings for one implementation,
workload and size. Native Crank debug and the interpreter supply
additional correctness checks.

Five jobs can run in parallel. Each job validates and measures all
implementations of its workloads serially on one runner.

| Group | Workload names for `--workloads` |
| --- | --- |
| `kv` | `kv` |
| `config` | `json` `config-check` `nbody` |
| `trees` | `packets` `binary-trees` `sort` |
| `logs` | `word-count` `expressions` `log-summary` |
| `ports` | `hash-mix` `split-once` `group-by` |

KV runs alone because its repeated file operations can dominate a runner.
The other groups balance validation, launches and full builds. To review
the split, compare the stage durations in the job logs. They include
warmups and setup outside the timed samples.

#### Hosts and pins

The workflow uses Ubuntu 24.04 x64 with Python 3.14.0, Node 24.11.1
and LLVM 22. [Compiler setup](../../scripts/ci_bootstrap.sh) pins Rust
1.99.0, Go 1.27.4 and Zig 0.17.1. The
[additional installer](../../scripts/ci_competitor_ports.sh) requires
Linux x86-64 with x86-64-v3 support for the pinned Blood binary. It
installs [Blood v0.0.25](https://github.com/anomalyco/blood/releases/tag/v0.0.25)
and [Goose v2026.6](https://github.com/aardappel/goose/releases/tag/v2026.6).
The installers verify archive SHA-256 digests before extraction, including
cache hits. The summary checks that the Blood and Goose executable digests
match across groups.
Keep the runtime and standard library directories beside each compiler.

To reproduce the selection locally, see the
[program commands and methodology](../../benchmarks/programs/README.md).
The workflow passes both executable paths to both phases. Every group
requires Zig. A default local run covers a smaller matrix.

#### What the reports check

The [driver](../../tools/bench/benchmark_programs.py) checks complete
stdout and exit status against shared Python expectations before timing
and verifies each timed run outside the clock. [Config check](../../applications/config_check/README.md#competitor-comparison)
also checks exact stderr and complete Wasm input consumption.
[Log summary](../../applications/log_summary/README.md#competitor-comparison)
checks native file arguments separately from stdin timing.
[KV](../../applications/kv/README.md#competitor-comparison) starts each
invocation in a fresh directory, compares stdout byte for byte and checks
the final filenames and file digests. Initial file writes and final
verification fall outside the timed interval. A rejected KV batch may
stop reading early.

Each implementation gets one untimed launch per size. The driver shuffles
the order in each round with a recorded seed. Small and medium inputs
each get 41 native rounds and large inputs get 21. Wasm and build
measurements use five samples.
The [summary](../../scripts/ci_competitor_summary.py) checks coverage
and reports each group's host. Missing or truncated data fail the
comparison. Read the tables as follows.

- **Native process time** includes startup through exit. Divide by C
  in the same round. **Wasm guest time** covers one call in a fresh
  Node instance. Divide Direct Wasm by Clang Wasm in the same round.
  The breakdown includes total process time, Node startup, adapter
  loading and input, module compilation, instantiation and guest time.
- **Paired ratios** report the median and an approximate 95% percentile
  interval from 2,000 seeded bootstrap resamples of the rounds. A ratio
  below one means less time than the reference. Different groups can
  run on different processors. Repeat on a quiet host before drawing
  conclusions, especially with just five Wasm rounds.
- **Build results** include full command wall time, executable or module
  bytes and three Crank compiler stages. Compiler startup, debug data,
  output selection and cache reuse affect these values.

The combined `benchmark-competitors-<run_id>-<run_attempt>` artifact
retains the Markdown summary and raw evidence for seven days. Each
group, including `ports`, contains `host.txt`, `programs/validation.json`
and `programs/report.json`. The workflow commits nothing back.

The `ports` job also compares split-once instruction counts for four
equal-size inputs on each native release. It reuses the validated
executables and checks each result against Python. The three columns
subtract whole-process Cachegrind Ir medians for the following inputs.

- **Search** moves the separator from the first to the last byte while
  keeping the same 32 bytes to sum.
- **Match and checksum** replaces a final miss with a hit on each line.
  This changes both the checksums and the counters printed at exit.
- **Iteration** compares 2,048 lines of 33 bytes with 512 lines of
  135 bytes. Both miss every separator. Longer lines replace three
  line breaks per group with payload.

These differences include any work the port combines into one loop.
Read them alongside the ordinary medium case. Each extra launch has
a ten-second limit. A dash means a required sample was unavailable.
The `split_controls` entries in `ports/native-metrics/metrics.json`
retain input digests, expected output and raw events.

#### Separate measurements

Manual runs and `bench/**` pushes also run two experiments on the
`config` host. Neither contributes cells to the 13-program comparison.

- [Config arena](../../tools/bench/benchmark_config_arena.py) uses a
  different parser and three rounds with native Crank, C, Rust, Go and
  Zig plus both Crank Wasm backends. It compares first and fourth guest
  calls, with three checked warmups for the fourth. Large-input peak
  RSS belongs to this experiment. It provides no Blood or Goose data.
- [Zig build times](../../scripts/ci_zig_build_times.py) compares
  ReleaseSafe, ReleaseFast and self-hosted Debug (`-fno-llvm -fno-lld`)
  with cold caches, an identical rerun and a one-line edit. These are
  compiler timings only.

Cachegrind instruction counts, compiler throughput and the Wasm fuel
checks use their own workloads and baselines. They cannot fill a
missing program timing or establish cross-language memory usage.

### Wasm application evidence

The [Wasm application workflow](../../.github/workflows/wasm-application-evidence.yml)
runs large log-summary, group-by, config-check, KV, hash-mix, split-once
and sort inputs through Direct Wasm and Clang Wasm. Four timed pairs
alternate which engine goes first. A separate instrumented run counts
executed instructions on each checked input. On pull requests the same
profiler also runs the base binaries. Parentheses in the traffic table
show nonzero differences (candidate minus base) for each engine. Guest
ratios compare the two candidate engines.

Read frame setup as a count of instructions from an initial stack-pointer
read through its first write. Later stack-pointer operations have separate
columns. Loads and stores include both program data and stack accesses.
Only bulk copies and fills report bytes. A smaller count alone cannot
establish a speedup or identify which optimization caused a change.
Inspect the call graph and hot functions in `profiles.json` alongside
the guest samples and module sizes in the artifact.
For sort, split-once and log-summary, [compare guest pairs on x64 and ARM64](wasm-host-comparison.md)
with the optional two-host run and offline report.

### Cachegrind instruction gate

`benchmark-cachegrind.yml` builds the five benchmark programs at base and
candidate and runs both under Cachegrind (see
[docs/guides/bench-measurement.md](bench-measurement.md)). The job fails when any Crank
release build executes more than 0.1% more instructions (`Ir`) than base; the
failure message and the summary list every offending program. A line
`PERCENT% [PROGRAM/BUILD BASE] reason` in `benchmarks/cachegrind/accepted.txt`
accepts a higher rise, by the owner's decision, against exactly that base
commit; the summary prints it, and it has no effect on later bases. The same
job compares each candidate release build with its own C port: kv fails when it
executes more than 1.25 times the instructions of C (the starter bar,
`MAX_C_RATIO` in `scripts/bench_cachegrind.py`), and the other programs'
ratios are report only. No accepted line raises that limit. C ports are never
gated against their base; simulated D1/LL misses, branch mispredicts and the
paired timing are report only. It runs on same-repository pull requests to
`dev` (never forks), on pushes to `dev` and `bench/**`, and by hand. It is
not a required check unless the owner makes it one in repository settings.

The paired timing step reports, per program, the child's CPU time (user+sys
from `os.wait4` rusage) as the primary figure and monotonic wall time
(`perf_counter_ns`) as secondary, each as base and candidate medians and the
median of ABBA per-pair ratios. The earlier wall time came from
`subprocess.run(..., timeout=600)`, whose wait polls with a sleep that doubles
from 0.5 ms, so a run was only noticed at 3.5, 7.5, 15.5, 31.5 ms and so on: an
11 ms binary-trees read as 15.6 or 31.6 ms, a false 2x against C. The child is
now reaped with a blocking `os.wait4`. GitHub's Hyper-V runners also tick at
64 Hz (15.625 ms), so a program whose median wall time is under 50 ms is therefore run several times back to back inside each
sample (the `Runs` column, the same for both arms, at most 64) so one sample
spans many ticks; times are reported per run. Timing stays informational:
only the instruction count gates.

### Native streaming comparison

The [streaming workflow](../../.github/workflows/streaming-evidence.yml)
runs on demand and when its driver, tests or workflow change in a PR to
`dev`. It compares the checkout with #386 (`7260bc48b`), immediately before
the streaming changes in #387. Each revision builds its own applications
and compiler on the same Linux x86-64 runner. Reproduce the comparison on
Linux with Clang, SQLite development files, GNU time and `prlimit` installed.
Use a separate checkout of the base revision.

```sh
python3 tools/bench/benchmark_streaming.py --base ../crank-base --output-dir outputs/streaming
```

Level-zero gzip compression and expansion use 4 and 40 MiB of raw data.
SQLite imports 4,096 and 40,960 binary records. Every application run has a
24 MiB address-space limit. Python checks the expanded bytes and every
database row after the timer stops. The two timed rounds reverse the order
of the revisions. Rates include process launch and use input bytes. They
are informational. A separate instrumented build measures Crank allocations.
SQLite's internal allocations contribute to process RSS and address space
but fall outside Crank's counters. See `results.json` for individual samples
and `summary.md` for medians, ranges and peak memory.

### Reference compiler archive cache

Correctness shards cache the pinned Zig, Go, rustc and rust-std download archives,
keyed by runner OS, architecture and the bootstrap script hash. Only raw archives
are cached; installed compiler trees are rebuilt in each ephemeral runner. Every
cache hit is checked against its expected SHA-256 before extraction. Invalid
entries are discarded, and replacement downloads must pass the same check.

This avoids repeated downloads on warm runs. It does not deduplicate sibling
misses on a cold run, cache LLVM's apt installation, or bypass tool-version and
binary-hash metadata checks. Timing savings have not yet been measured.

### Changed-path benchmark gate

`benchmark changes` (`.github/workflows/benchmark-changes.yml`) runs
`tools/bench/bench_changed.py --max-count-increase 1` on pull requests to `dev`. Executed
Wasm instruction cost and, for the programs suite, native user-space
instruction counts gate the check; timings are informational. Native counts
come from `crank_lang/tooling/native_instruction_profile.py`, which compiles `tools/icount.c` on
demand and uses `perf_event_open` on the medium input of each program; the C
ports (-O3) are counted beside them as a native/C ratio, not gated.
A rise the owner accepts passes when the pull request adds a line
`PERCENT% [SUITE ROW] reason` to `benchmarks/count-gate/accepted.txt`, where
ROW is the gated key without ` executed cost` or ` executed total` (for
example `[programs word-count small direct]`). PERCENT is added to the limit
of that one row; only lines the pull request adds count, and the report lists
them.

`perf_event_open` needs a hardware PMU and `kernel.perf_event_paranoid` of 2
or lower. GitHub-hosted runners are Azure VMs whose PMU exposure is not
documented, and the workflow sets nothing for it; when the counter cannot be
opened a gated run fails, because it would pass with native code unchecked.
The workflow passes `--no-native-counts` until the counter is shown to work
there: the report then says `native counts unavailable: <reason>` and those
rows are skipped. Run the gate locally for native evidence:

```sh
python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --suites programs --samples 1 --max-count-increase 1
python3 crank_lang/tooling/native_instruction_profile.py path/to/program --input input.bin --functions
```

Each programs run also prints a per-function comparison of the native build
against its C port, report only (never gated): `<workload> medium gap <label>
native estimate`, `c-port estimate`, `native/c-port` and `native share`.
`GAP_FUNCTIONS` in `crank_lang/tooling/native_instruction_profile.py` maps C port functions to
Crank functions (binary-trees: `build` to `build`/`bottom_up`/`make`,
`check` to `check`/`tree_check`); programs the -O3 port inlines into
`main` compare the whole program. Samples outside the program go to
`libraries` (libc, the dynamic loader). Each estimate is the group's sampled
share times the exact instruction count. Shares come from `perf record -e
instructions:u` when perf is installed, otherwise from `tools/isample.c`
(`perf_event_open` instruction-pointer sampling, period about 4M
instructions or a tenth of a short run, up to 50 runs for about 1000
samples). Accuracy: the `native share` row carries the binomial standard
error, about 1.5 percentage points of the total at 1000 samples; the
`gap sampling` row gives the sample, lost and throttled counts. Kernel
throttling (`kernel.perf_event_max_sample_rate`) drops some samples on short
runs, so treat groups under a few percent as noise.

### Compiler throughput gate

The `compiler throughput` job (same workflow, `benchmark-changes.yml`; not a
required check, the owner's setting) runs
`tools/bench/bench_changed.py --suites compiler-throughput --max-compiler-increase 2
--max-compiler-total-increase 5`. It
counts user-space instructions of the Python compiler for `crank check`, emitting C (no Clang) and emitting Direct
Wasm, on `examples/numeric.crk` (small),
`applications/graph_analyzer/main.crk` (largest application on `dev`) and
`tests/pass/collection-imports.crk` (import-heavy), and divides by the
non-blank lines of every source the program loads, library included. Base and
candidate run on the same machine in the same job; no stored numbers.

The counter is chosen once per run (`--counter auto`) and named in the report;
both trees use it. First `perf_event_open` through
`native_instruction_profile.count`, which needs `kernel.perf_event_paranoid`
of 2 or lower (Ubuntu runners ship 4, so the job lowers it to 1 with sudo
first) and a PMU that reads above zero. Otherwise Valgrind
(`--tool=cachegrind --cache-sim=no`, the `I refs` line), on the import-heavy
source only because it runs the compiler 30 to 50 times slower. If neither
works the job fails; it never passes uncounted.

What is fixed so the count repeats: `PYTHONHASHSEED=0`; address-space
randomization off (`setarch -R`: with it on, one tree spreads 0.5%, off it
spreads 0.0003%); both trees copied to one path (the path is in the emitted C
and in string hashes: 0.5% between two directory names); byte-code cached
under a fixed prefix after one uncounted run of the same command, so no side
pays for compiling the compiler's own modules; no compiler cache is read
(each run parses afresh).

Limits: instructions per line may rise 2% over base in any of the nine
metrics, and the total of a source 5%. The total is gated too because loading
more library lowers the figure per line while the build gets slower. A pull
request whose features justify more adds a line
`PERCENT% [imports check total] reason` to
`benchmarks/compiler-throughput/accepted.txt`. The brackets name a source, a
mode, and `total` or `per-line`; a word left out covers all of them, and a
line without brackets covers every metric. The job allows the limit plus the
percent of the lines the pull request adds (lines already on `dev` do not
count), and the report lists them, so the rise is argued in the diff. Local run, about 45 s:

```sh
python3 tools/bench/bench_changed.py --base origin/dev --suites compiler-throughput --max-compiler-increase 2
python3 tools/bench/bench_changed.py --suites compiler-throughput --spread 10   # repeatability
```

Evidence behind 2%: 10 repeated runs of one tree differ by at most 0.0003%.
Between the last 10 commits on `dev`, the largest rise of any metric was
+1.31% (trap reports in Direct Wasm), then +0.84% and +0.70%; rises of
0.4-0.8% in `emit-c` also appear without compiler changes, because the order
of names in sets moves with the program's identifiers.
