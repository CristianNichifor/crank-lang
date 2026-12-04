# Configuration application results

Five local randomized rounds on clean commit `e357677` completed with all 135
timed executions, 90 warmups and 1,564 preflight comparisons passing. All source
and artifact hashes were unchanged. The independent port suite passed 932
comparisons, including exact input limits and read errors. No compiler changes
were made for this benchmark.

The [full report](results/e357677/report.md) includes all input sizes, observed
ranges, build times, artifact bytes and limitations. The [exact raw archive](results/e357677/raw.json)
contains the commands, versions, input/source/binary fingerprints and samples.
It is a byte-for-byte copy of the measured raw output. Report rendering was
subsequently corrected only to label unavailable RSS explicitly; samples were
not edited or rerun.

## Large input: 2,048 entries, 194,973 bytes

| Native executable | Median process wall ms |
| --- | ---: |
| Unified release | 16.949 |
| C | 9.126 |
| Rust | 10.126 |
| Go | 10.859 |
| Zig ReleaseSafe | 15.660 |

These times include process startup, stdin/stdout, parsing and cleanup.
Unified is about 1.86× C's median time here. This establishes a workload-specific
gap worth profiling; it does not identify its cause. All ports use linear
duplicate search and owned decoded fields, but runtime allocation, UTF-8
validation, input buffering and record representation differ.

| Unified Wasm backend | First guest call ms | Fourth guest call ms |
| --- | ---: | ---: |
| Direct | 53.849 | 34.817 |
| Clang release | 113.950 | 66.749 |

Direct was faster on this large workload in this run. The same ordering does
not hold for every size: small-input fourth-call medians were 0.436 ms direct
and 0.137 ms Clang. Fourth calls may still include tiering; this is not a claim
of universal steady-state superiority or an explanation of V8 internals.
Do not compare guest-only times directly with native process-wall times.

Direct full build median was 221.770 ms versus Clang Wasm's 1,238.525 ms;
unstripped Wasm artifacts were 34,024 versus 98,744 bytes. Build caches were
warm and unmanaged. Cached Go builds and Zig's build behavior make a general
compiler-speed ranking inappropriate. Debug metadata and embedded runtimes
also make as-built executable sizes different from normalized release sizes.

Peak memory was not measured (`/usr/bin/time` unavailable). Project builds and
tests were stopped, but other machine activity was not controlled. Five rounds
and their ranges are useful initial evidence, not confidence intervals.

The next foundation decision should follow profiling of this application:
separate duplicate-search cost from byte validation/copying and allocation,
then isolate the native overhead before changing compiler or library behavior.
No optimizer, hash map or parser rewrite is included in these results.

The subsequent [native diagnostic profile](profile/FINDINGS.md) localizes most
of the measured native discrepancy to duplicate comparison, without modifying
production parser semantics or claiming an explanation for the Wasm ordering.

The subsequent [native byte-equality optimization](native-byte-equality/RESULTS.md)
passed the full correctness/sanitizer gate and measured a 1.744× median paired
process speed ratio on the same large configuration workload. The original
results above remain unchanged historical evidence.
