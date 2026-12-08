# Single-copy semantic-session measurements

Measured commit: `b1fda97742cef5741af62a444e64b87321d1d119` (clean checkout). The archive commit is later. The candidate removes the redundant second miss-side IR copy while retaining one private cache snapshot and independent hit copies. Profile instrumentation is inert without a recorder.

## Method and verification

Same harness and synthetic workloads as the f2fac24 archive: 9,968 / 49,808 / 99,608 lines; fresh and session arms; cold, unchanged, leaf-body and public-interface requests; max_entries=1. All 24 untimed requests and 72 timed requests passed complete-IR/source/counter checks. Three rounds alternate arm order. No measurement retries or discarded samples. The raw report is byte-identical to rendering raw.json; root independently checked summaries, verification digest, round order and every measured worker against the reference.

This measures the persistent compile API, including its discovery/guards/copies. It excludes backend emission, linking, execution and separate CLI startup. Whole-worker peak RSS includes bootstrap, all four requests and post-call canonical verification; it is not isolated cache memory.

## Observations

At 100k lines, session/fresh median seconds were: cold 24.631/14.601; unchanged 11.366/14.843; leaf edit 28.809/15.463; interface edit 28.547/16.835. Same-round median session/fresh ratios were 1.825, 0.718, 1.863 and 2.039 respectively. Ratios are calculated within rounds, not by dividing independent medians.

Large-worker median peak RSS was 1388.4 MiB for session and 732.9 MiB for fresh. The prior f2fac24 run observed 1655.4/732.5 MiB and 32.430/33.630-second session leaf/interface medians. These are separate runs, not a simultaneous baseline/candidate experiment: do not attribute every difference to the removed copy. Current ranges are wide (including 50.095-second large session cold and 37.772-second large fresh unchanged samples); every sample remains in the evidence.

The result still supports a limited conclusion: unchanged requests benefit from reuse, but misses remain substantially slower than fresh compilation. It does not establish a CLI speedup or general incremental semantics. Further work must avoid whole-program miss overhead; emitted-C reuse is separately scoped and not measured by this harness.

## Host and evidence

Run interval: 2026-12-08 10:13:15–10:49:15 UTC (36 minutes including untimed harness work). 16 logical CPUs, powersave governors, turbo enabled. One-minute load was 4.537 at start and 5.294 at end. User cleared the machine; project builds/tests were idle during timing, with minimal read-only source inspection. No machine-wide isolation or core pinning was imposed.

`sha256.json` hashes the archived files. Original evidence lives in `outputs/semantic-session-b1fda97-run`; raw absolute paths refer to that original location. The initial verification launch was refused before compilation because its output directory contained its log; that failed log remains local at `outputs/semantic-session-b1fda97/verify.log`. The successful verification and single measurement used a new directory. No timed run was restarted.
