# Compare Direct and Clang Wasm on x64 and ARM64

The [Wasm application evidence workflow](../../.github/workflows/wasm-application-evidence.yml)
runs on x64 by default. When the CI slot is clear, request both architectures
on the same revision.

```sh
gh workflow run wasm-application-evidence.yml --ref dev -f include_arm64=true
```

Find the resulting run ID in Actions. Download both artifacts into a fresh
directory. Replace `RUN_ID` and `ATTEMPT` below with the numeric run ID and
attempt number. The first attempt is 1.

```sh
gh run download RUN_ID --pattern 'wasm-application-*' --dir wasm-results
python3 -m tools.bench.compare_wasm_hosts \
  wasm-results/wasm-application-RUN_ID-ATTEMPT \
  wasm-results/wasm-application-RUN_ID-ATTEMPT-arm64
```

The command only reads `host.txt` and `profiles.json`. With one directory it
reports which architecture is missing. For two directories it requires
distinct architectures and the same revision, Node version, Node flags,
inputs, expected results and module hashes for sort, split-once, log-summary and group-by.
A module mismatch means the two machines ran different binaries. Check
the compiler versions in each `host.txt` before comparing timings.

## Reading the Direct / Clang results

Each row covers one large input on one host. Direct and Clang times are
medians in milliseconds. The ratio column takes the median of four
within-round Direct / Clang guest time ratios. A value of 1.20 means Direct
took 20% longer by that measure. Dividing the two median times can give
a different value.

The two order columns each cover two rounds. If the faster engine changes
with order, repeat the run before attributing the difference to code
generation. The last column counts strict Direct wins across all four
pairs. Keep each host separate and check small inputs and module sizes
before accepting an optimization. These samples cover the candidate
engines only. For changes against the PR base, see the separate instruction
counts in the [workflow summary](ci.md#wasm-application-evidence).

## Compare Direct Wasm against the first parent

To test a change on both x64 and ARM64, dispatch the workflow on the
branch containing the change. For example, after a squash merge into
`dev`, run the following while the merge is still the tip.

```sh
gh workflow run wasm-application-evidence.yml --ref dev -f compare_parent=true
```

This option selects both hosts automatically. Each builds sort, split-once,
log-summary and group-by using the compiler at the selected commit and the
compiler at its first parent (`HEAD^1`). The temporary parent checkout uses
the selected commit's four workload directories and its `base` and `core`
libraries. The job compares Crank source, manifest and lock file hashes
before timing. A mismatch or a parent compiler that cannot build the
selected sources stops the comparison.

The selected commit supplies one large input, expected output and Node
runner for both revisions of each workload. Each timed invocation checks
the output and input consumption.

Read **Direct Wasm against the first parent** in each job summary or in
the downloaded `summary.md`. These ten fresh pairs per workload are
separate from the four Direct / Clang pairs. The parent runs first in
five pairs and the candidate runs first in the other five. The ratio
divides candidate guest time by parent guest time within each pair.
A ratio below 1 favors the candidate. A positive byte or instruction
change means the candidate module grew or executed more instructions.
When **Same module** says yes, the bytes are identical. Treat any timing
difference for that workload as a measure of noise.

The 95% interval comes from 2,000 seeded bootstrap resamples of the ten
pairs on that host. If it includes 1 or the two orders disagree on the
faster revision, repeat the comparison before claiming a speedup. Inspect
both hosts separately and verify small-input costs before adopting a change.

The candidate revision appears on the first line of `host.txt` and the
parent revision in `base-sha.txt`. In `profiles.json`, `direct_source_sha256`
lists the shared source hashes. The `direct_parent` section
records the parent profile, execution order, raw guest times for both
revisions and paired statistics. The corresponding `workloads` entry
contains the common input metadata and the candidate Direct profile.
Check both module hashes across hosts before comparing results. The
offline command above reports only the Direct / Clang pairs. Pull request
jobs retain their existing instruction comparisons against the PR base.
