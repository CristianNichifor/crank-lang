# Borrowing workload checkpoint

Measured source commit: `b2743e5ec16b77f4bb9d374479c5c08074841d5c`.
The user authorized the quiet-machine window. All project workers were idle
while measurement ran from a clean tree. No system settings were changed.

Commands (reuse the verification output directory in place):

```sh
python3 benchmark_borrowing.py verify --output-dir /tmp/borrowing-b2743e5-verify --iterations 10000
python3 benchmark_borrowing.py measure --output-dir /tmp/borrowing-b2743e5-verify --iterations 10000 --samples 5
```

Both commands exited 0. Untimed preflight checked 90 calls. Measurement recorded
90 samples across five paired rounds, with 135 checked warmups and nine separate
whole-process peak RSS observations. Source, snapshot, tool and artifact hashes
matched after measurement. Original artifacts remain in the output directory;
absolute commands in the raw evidence refer to those paths.

Each invocation builds arena-backed Map/List values once, then performs 10,000
read iterations (except the construction-only control), and cleans up. Borrowed
reads have a closed 11-function allocation-effect proof plus unchanged live-count
and arena-remaining assertions. The copying control follows the same queries and
checksum but requests 70,000 extra heap buffers and copies 520,000 payload bytes
at source level. These are explicit additional operations, not a compiler-only
comparison or runtime locking overhead. No pure-read time is inferred by
subtracting construction medians.

Borrowing was faster in all five fourth-call pairs on each engine. Median
same-round copying/borrowed time ratios were 1.139 native, 1.475 Direct Wasm and
1.206 Clang Wasm. First-call Clang Wasm reversed this result: copying was faster
in all five pairs (median ratio 0.717). The cause is not established; neither
that reversal nor the retained Direct first-call outlier is discarded.

Native C-call intervals exclude post-call result checking/stdout flushing;
Wasm guest intervals include marker callbacks. Process wall times include all
warmups on fourth-call runs and are stored separately. These host costs are not
claimed equivalent across engines. Five observed ranges are not confidence
intervals and do not establish a universal improvement.

RSS uses the recorded Linux wait4 native supervisor, independent of
/usr/bin/time. Each value is one separate first-call whole-process observation,
including the native dlopen runner or Node runtime; it is not live collection
heap. Borrowed and copying native RSS were 2372 and 2332 KiB respectively, so
this run does not establish a lower whole-process memory footprint for borrowing.
The harness checked RSS-run status/output, but raw.json stores RSS values and
collector provenance, not separate per-observation output receipts.

CPU/load/frequency-policy observations bracket the timing jobs outside timers.
The one-minute load was about 3.94 before and 4.22 after. User-cleared project
quiet does not establish machine-wide isolation, constant frequency or pinned
cores. See raw.json for the complete observed settings and timestamps.

Independent read-only review rehashed all 724 source and snapshot pins, five
tools, artifacts and RSS collector; reproduced all 90 seeded jobs, all 18 timing
summary rows and six paired comparisons; and verified render(raw) equals the
report byte-for-byte. It did not rerun programs or collect measurements.

The archived raw.json, report.md and verification.json are byte-identical copies
of the original outputs. SHA256SUMS covers this archive, including the preserved
RSS collector. No historical results were overwritten.
