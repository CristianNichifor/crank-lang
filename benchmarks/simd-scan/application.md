# Service scans in log-summary

Run `gh workflow run simd-scan.yml --ref dev -f wide=true`. Each hosted
Linux x64 and ARM64 job writes `app/log-summary.json` in the
`simd-scan-code` artifact. Check the revision, architecture, toolchain,
CPU features and `smoke` flag before comparing results.

The [driver](../../tools/bench/simd_scan_app.py) builds temporary copies
of [log-summary](../../applications/log_summary/README.md) with
`--target native --release`. It keeps the original CLI entry point and
changes only the service-name scan in the parser. The standard CLI still
frames lines, validates fields, ranks services and writes the full report.
Service names longer than 64 bytes remain invalid.

| Label | Service scanner |
| --- | --- |
| `word` | Unchanged application with `bytes.visible_ascii_end` |
| `scalar` | Walk one byte at a time |
| `simd128` | Check 16 lanes and locate the first stop |
| `simd256` | Check 32 lanes and locate the first stop |
| `grouped256` | Check two independent 32-byte blocks and merge their masks |
| `logical64` | Build a private pair of 32-byte vectors and compute a 64-bit mask |
| `control_a`, `control_b` | Repeat the same word executable to estimate noise |

Both [64-byte scanners](service.crk) use bit zero for the first byte,
read only complete blocks, then use the 32-byte loop and scalar tail.
The compiler may produce identical instructions for the two sources.
`identical_wide_binaries` compares the complete executable bytes.
Different binaries do not prove different hot instructions. Inspect
`app/grouped256.asm` and `app/logical64.asm` from the measured executables.
Each arm's linked disassembly has a digest in `builds`. The driver rechecks
each binary against its build digest before collecting disassembly.
No candidate requests AVX-512 or changes the public mask layout.

## Corpus and checks

The [input generator](../../tools/bench/simd_scan_logs.py) uses the
application's independent Python model. Every process must exit successfully,
write exactly the expected stdout and leave stderr empty. All six executables
first check every input, including empty input and a malformed corpus
covering the line-length limit, recovery and an unterminated final line.

Timed inputs are `small` (16 rows), `cache` (1,024 rows), `streaming`
(800,000 rows) and `boundaries` (shuffled valid, oversized and invalid
names at varying offsets). The first three use ordinary log data. The
boundary fixture adds message padding so a full 64-byte load can be legal
even when the first service-name byte stops the scan. Use it to explain
behavior at lane boundaries. Evaluate application benefit on ordinary logs.
The sizes describe working sets. Cache residency and sustained memory
bandwidth are unmeasured.

## Reading the results

A full run uses 24 passes per input, balancing all eight labels across
positions and adjacent pairs within a pass. Smoke mode uses eight passes,
a shorter boundary fixture and 16,384 streaming rows. Each invocation gets
a fresh process and reads an input file through stdin. Wall time includes
launch, parsing, aggregation and output, ending when the child is reaped.
The driver checks stdout after timing. Linux `wait4` reports per-child
user plus system CPU time. Separate runs through the
[native supervisor](../../crank_lang/tooling/benchmark_rss.py) measure
peak resident memory in KiB without inheriting the Python driver's peak.
Each arm has three memory runs per input (one in smoke mode). Every run
checks the same status, stdout and stderr. The small supervisor still
contributes a pre-exec floor. Keep zero readings and treat the memory
numbers as coarse observations.

`cases` retains ordered raw samples, medians and nearest-rank p95 for wall
time, CPU time and peak RSS. `builds` records source and executable digests
and binary sizes. `inputs` records input sizes and input and stdout digests.
Each `paired_speedup` is the median of same-pass baseline time divided
by candidate time. `wins` counts strictly shorter candidate wall times.

- `vs_word` compares each candidate with the current word implementation.
- `logical64_vs` compares the private 64-byte representation with each
  other scanner, including grouped 256 and the single 256-bit loop.
- `control` compares the two identical word runs.

Repeat on independent hosts. Require gains beyond control variation over
the fastest existing approach, inspect small-input and p95 costs and check
binary size before changing application dispatch. A boundary-only win
cannot justify a language or dispatch change.
