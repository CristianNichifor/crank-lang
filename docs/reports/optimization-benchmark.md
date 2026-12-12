# Controlled optimization comparison

`tools/bench/benchmark_optimizations.py` compares native `none`, `thin` and `full` LTO modes
from one candidate snapshot, plus Direct Wasm compiled by baseline commit
`fddf64a` and by the candidate. The baseline abbreviation is resolved to the full
commit before `git archive` creates an immutable source archive in the output
directory. The candidate sources are copied into a separate pinned snapshot.
No branch or worktree is changed. The arena parser and every `core/*.crk` source
must match between snapshots. Compiler code changes and native flag changes are
recorded as distinct comparisons.

The harness requires Python 3.12 or newer for `tarfile.extractall(filter="data")`,
plus Git history containing baseline commit
`fddf64acd8321a3d86fa135a2562facba5f40cd6`. A shallow clone or a source package
without that history cannot prepare the baseline; make the commit available
before verification. Extraction uses the data filter and the archive itself is
retained and hashed.

Run untimed verification first, using a fresh ignored or external output path:

```sh
python3 tools/bench/benchmark_optimizations.py verify --output-dir outputs/optimization-comparison
```

Verification builds all five artifacts, checks each against the existing full
223-case arena corpus and independent oracle, and checks all four calls on each
small/medium/large workload for each Wasm artifact. It uses the shared arena
verification helpers without performance clocks. Native stdin uses the same pipe
transport as prior parser benchmarks: status and stdout are checked exactly;
native consumed bytes are not observed. Wasm consumed bytes and every warmup
result are checked. Independent parser tests establish native EOF behavior.

After the code is committed and a matching verification has completed, the owner
can run measurements in a quiet project window:

```sh
python3 tools/bench/benchmark_optimizations.py measure --output-dir outputs/optimization-comparison --samples 5
```

Measurement requires a clean committed source snapshot, matching source/tool
pins, the verified artifacts, and no existing `raw.json`. A verification from a
dirty candidate does not qualify after committing; use a fresh directory and
verify the committed snapshot. Each run rebuilds and preflights before recording
execution samples. Five seeded rounds are the default, with at least three
required. Each input/mode group keeps its native triple or Direct pair adjacent,
shuffling within groups and shuffling group order each round. Build invocations
are measured separately from execution. Native object-cache receipts are read
after their build timers stop and separately for each LTO mode.

Native process time includes startup, pipe I/O and cleanup. Wasm first/fourth
guest time excludes Node startup, module compilation and instantiation; the raw
record retains those separate metrics. A fourth-call sample checks three warmups
on a fresh instance. These metrics must not be compared as interchangeable
runtime measurements. Repeated build timings include source checking/emission,
validated module-object reuse and relinking; they do not measure cold compilation.
Thin/full LTO may improve generated code while adding link work.

`verification.json` and `raw.json` retain full snapshot pins, baseline archive
hash, candidate commit/dirty state, exact commands, tool identities, artifact and
input hashes, oracle fingerprint, memory limits, preflight counts and cache
receipts. Source, archive, tool, artifact or dirty-state drift rejects the run.
`report.md` shows medians and observed min–max ranges. It also summarizes
same-round candidate-minus-baseline deltas and candidate/baseline time ratios:
native thin/full versus none, and Direct candidate versus baseline, for builds
and each compatible input/runtime mode. Summaries are calculated from paired
samples, rather than subtracting or dividing independent medians. A positive
delta or ratio above 1 means more elapsed time. Zero baseline samples make the
ratio undefined; missing or duplicate pairs reject summary generation. The
summaries and individual samples remain in `raw.json`. Ranges are not confidence
intervals, and these descriptive comparisons do not promise a runtime gain. The
Direct comparison includes all compiler changes since the baseline, so it does
not isolate one optimization's causal effect.

Measurement requires Linux child peak RSS collection through the existing
`benchmark_rss` collector. One checked large-input observation per variant runs
outside the timing samples: a native process or Wasm first-call process/instance.
The recorded KiB include the entire target process and Node runtime, not live
parser heap. Missing RSS rejects the run. The collector executable and C source
are preserved and hashed in the output directory; executed and preserved files
are rechecked before accepting the report. Source pins include the shared corpus
and host scripts, and the oracle fingerprint is guarded through the run. No real
ARM64 or universal speedup claim is established by this harness.

To compare a later narrow compiler change, pass `--baseline FULL_COMMIT` to both
verify and measure. The default remains the historical baseline above. The
resolved baseline commit is pinned in the archive and measure rejects a
baseline different from its verification. This changes neither the workload
nor the native comparison modes.

Experimental immediate-try push fusion is opt-in. Pass
`--candidate-fuse-try-push` to both verify and measure to enable it only in the
Direct candidate; baseline/native commands are unchanged. Measurement rejects a
flag different from verification. Keep default versus experimental results
separate: the 9978d44 experiment found a medium fourth-call regression despite
large-input gains.
