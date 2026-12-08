# Persistent semantic-session measurement at f2fac24

Measured source commit: `f2fac24f0b9e278057d20f1d0bc31c13f348d109`.
This archive records the experiment; the compiler implementation is the one
merged in PR #15. The subsequent archive commit is not the measured revision.

The clean frozen worktree first passed 24 untimed requests, then completed
three paired rounds: 18 fresh worker processes and 72 timed compile requests.
Every result matched its fresh complete-IR reference, including evaluation
order, mutable sharing and metadata. Compiler/source/tool pins matched after
the run. No requests were discarded or repeated.

## Result

Unchanged source benefits from the opt-in persistent session, but cold and
edited requests are slower and process peak RSS is higher. This is not yet a
general incremental-build speedup or a reason to enable the session by default.

| Generated lines | Fresh unchanged request, median s | Session unchanged request, median s | Median paired reduction |
| ---: | ---: | ---: | ---: |
| 9,968 | 1.122 | 0.974 | 13.1% |
| 49,808 | 6.193 | 4.125 | 33.0% |
| 99,608 | 13.288 | 9.538 | 28.2% |

Reductions use the median of same-round ratios, not a ratio of independently
computed medians. `report.md` contains every median, observed min/max and paired
ratio; these ranges are not confidence intervals.

At 99,608 lines, session leaf-edit and interface-edit requests have medians of
32.430 s and 33.630 s, versus fresh medians of 13.696 s and 13.598 s. The median
paired session/fresh ratios are 2.363 and 2.605 respectively. Session cold misses
also cost more: 26.137 s versus 13.673 s fresh.

Median whole-worker peak RSS at 99,608 lines is 1,655.4 MiB for the session and
732.5 MiB fresh (about 2.26 times). This is cumulative process high-water RSS,
including bootstrap, all four requests, retained IR and post-call graph
verification. It is not live heap, cache-only memory, or per-request allocation.
The session retains at most one entry here; the API default is eight entries.

## Scope and next decision

The timed interval is only the compile API call. It includes the session's
own discovery, validation and snapshot copies, but excludes process bootstrap,
backend emission/linking, source generation and harness result validation.
Ordinary separate CLI invocations do not share this cache. Fresh mode has
neither a semantic cache nor a ParseCache. These are synthetic arithmetic and
generic-specialization workloads, not a production application.

The current miss path makes two deep copies, and the previous cached snapshot
survives until the replacement is published and eviction runs. Those are code
facts, not an attribution established by this measurement. The next bounded
step is profiling discovery, identity checks, snapshot copying and eviction
separately before changing cache representation or enabling CLI integration.

Each process follows cold -> unchanged -> leaf edit -> interface edit;
edits are cumulative. Mode order alternates by round. OS caches are unmanaged.
The user cleared the machine for measurement; no other project workers ran.
There was no core pinning or machine-wide isolation. Host snapshots record
16 logical CPUs, powersave governor, turbo enabled, and 1-minute load average
4.17 at start / 3.38 at end. The snapshots bracket the roughly 31-minute run;
that elapsed time also includes untimed result verification.

## Evidence

`raw.json`, `report.md`, `verification.json`, the measurement/verification logs,
and host snapshots are byte copies of the original evidence. `sha256.json`
records their checksums. The raw report embeds all measured receipts and the
verification references, including source/compiler identities, scenario order,
cache counters, complete-IR hashes, timings and RSS. Absolute source paths refer
to the original frozen worktree; a new checkout needs fresh verification.

Original command sequence (from that worktree):

```sh
python3 benchmark_semantic_session.py verify --output-dir outputs/semantic-session-f2fac24
python3 -u benchmark_semantic_session.py measure --output-dir outputs/semantic-session-f2fac24 --rounds 3
```
