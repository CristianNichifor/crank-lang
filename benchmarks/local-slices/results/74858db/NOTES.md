# Immutable local slice experiment: hold

Measured source commit: `74858dbe438f205168e0836145444bb128e3d8c0`.
Decision: **no observed borrowed runtime benefit; keep the optimization unmerged**.
The code-size/frame changes below do not establish an end-to-end speedup.

The owner confirmed a fresh quiet-machine window. The measurement receipt records
that clearance at `2026-12-06T20:07:37Z`. Source verification and measurement ran
from the clean frozen commit. No system settings were changed. Archiving this
evidence adds files after that source freeze; the recorded measured source pins
remain those of `74858db`.

## Comparison and protocol

This compares one compiler snapshot with only the new local slice selector
disabled for baseline and enabled for candidate. Existing parameter descriptor
caching stays enabled in both. The borrowing workload, libraries, tools, oracle
and original full-call Node runner are identical. This is not a comparison of
two historical compiler revisions or of borrowing versus copying.

The recorded output directory was `/tmp/crank-local-slices-74858db-verify`.
The commands were:

```sh
python3 benchmark_local_slices.py verify \
  --output-dir /tmp/crank-local-slices-74858db-verify \
  --wasmtime-python /home/cristianvn/Work/Dev/Repos/cnwebify/language-prototype/outputs/portability-tools/bin/python
python3 benchmark_local_slices.py measure \
  --output-dir /tmp/crank-local-slices-74858db-verify \
  --quiet-window 'Owner confirmed machine is quiet in the current turn; recorded 2026-12-06T20:07:37Z'
```

Both phases exited zero. Untimed validation checked 60 calls in Node and 60 in
Wasmtime 51.0.0, including scalar digests, complete markers, zero consumed input,
guest live-allocation/Arena-bump invariants and final live0 cleanup. The closed
transitive allocation proof applies to borrowed reads, not to the clone kernel.
The candidate's two `parcels` bindings were selected, initialized and consumed;
this was not a no-op comparison.

The measurement used 10,000 iterations, seed 815293 and nine paired rounds:
108 timed samples, 54 adjacent baseline/candidate pairs and 162 checked warmups.
Variant order alternates from a seeded starting side, giving four/five orders
per group. First/fourth labels mean fresh processes/instances with zero/three
checked warmups. Every invocation rebuilds and destroys its own collections.
Node 25.1.0 used `--no-wasm-lazy-compilation`. Wasmtime supplied untimed
validation only.

## Observed results

| Borrowed call | Baseline median ms | Candidate median ms | Paired candidate-minus-baseline median ms [min, max] | Median paired candidate/baseline ratio | Candidate faster |
| --- | ---: | ---: | ---: | ---: | ---: |
| First | 12.9374 | 13.5010 | +0.4946 [-1.2963, +2.6249] | 1.0394 (+3.94%) | 2/9 |
| Fourth | 4.6061 | 4.6600 | +0.0889 [-0.1277, +0.5048] | 1.0194 (+1.94%) | 3/9 |

Both paired ranges cross zero. These nine-round observed ranges are not
confidence intervals, and no significance or universal regression is claimed.
They do not support adopting this candidate for borrowed full-call latency.
The clone/control observations and first/fourth reversals remain in raw.json
and report.md; favorable observations are not selected as the adoption metric.

Full export calls include construction, reads/copies, checks, cleanup and marker
callbacks. Compile/instantiate and process times are separate raw fields. No
construction-control subtraction or isolated read-phase timing is inferred.

The module shrank from 44,960 to 44,916 bytes. The two read-phase frame sizes
fell from 440 to 424 and 760 to 744 bytes. Per-function static diagnostics are
preserved for both variants. These are emitted-code/frame observations, not
dynamic instruction counts, heap measurements or a causal explanation of timing.

Six separate checked, untimed first-call RSS observations cover both variants
and all three functions. Borrowed RSS was 58,968 KiB baseline and 58,860 KiB
candidate; control increased by 112 KiB and clone by 352 KiB. Each is one Linux
wait4 whole-Node-process peak, not live collection heap. No lower heap usage or
reproducible RSS benefit is established. Both modules declare two initial Wasm
pages and no maximum.

Host conditions bracket the timing jobs. One-minute load was about 1.59 before
and 1.38 after. Owner-cleared project quiet does not establish machine-wide
isolation, fixed frequency, CPU pinning or equivalence across architectures.
This is one x86_64 Node run; it supplies no ARM64 performance result.

## Evidence and independent audit

The archived raw.json, report.md, verification.json and variant diagnostics are
byte-identical to their original outputs. independent-audit.json is the separate
read-only audit result. It rehashed 741 current source pins and their snapshot,
four tool binaries, 44 Wasmtime distribution files, artifacts and retained RSS
collector; independently reproduced the seeded schedule, warmup/call validation,
all six paired summaries, win counts and rendered numeric rows. It reran no
guest code and collected no measurements.

The original raw stdout serialization is represented by hashes plus checked
structured records, not preserved verbatim streams. The audit validated those
records; it did not reconstruct and rehash the original serialization. The RSS
collector's temporary build executable was removed by normal cleanup; the
retained executable matched its recorded hash at audit. This minimal source
archive keeps its receipt and C source, not binaries. The full run tree was also
preserved in the owner's ignored benchmark-archive outputs. Absolute commands in
the receipts refer to original execution paths and are not rewritten here.

SHA256SUMS covers every archived file except itself. No historical archive or
measured artifact was modified. This evidence does not authorize merging the
optimization or further measurement without a new owner-cleared window.
