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

The [line reader](../../core/lines.crk) hands the [parser](../../applications/log_summary/entry.crk)
one line at a time, excluding LF and retaining CR. Only the bytes from the
service start through that line's end are available to the first load.
For each input, `eligibility` records calls reaching the service scan, calls
with at least 64 bytes remaining and the longest remaining suffix. These
counts come from the input before timing. A short name followed by a long
message can qualify even when the first stop is in lane four.

| Timed input | Full run | Expected 64-byte coverage |
| --- | ---: | --- |
| `small`, `cache`, `streaming` | 16, 1,024 and 800,000 rows | None. These retain the original fallback controls. |
| `short` | 65,536 rows | None. Original messages. |
| `mixed` | 65,536 rows | Some. About two thirds of valid messages include request details. |
| `extended` | 65,536 rows | At least 99%. All valid messages include request details. |
| `boundaries` | 16,512 rows | All. Shuffled valid, oversized and invalid names with message padding. |

The three matched inputs start from the same prefix of `streaming`. They
keep service names, timing fields, malformed lines and ordering fixed and
omit the last LF. Only message contents change. Request IDs, routes, status
codes, response sizes and occasional retry details give different tail
lengths. The oracle must produce identical output for all three inputs.
The driver rejects unexpected coverage before timing. Compare scanners
within each input, since message length also changes the bytes read and
line framing work. The sizes describe working sets. Cache residency and
sustained memory bandwidth are unmeasured.

## Reading the results

A full run uses 24 passes per input, balancing all eight labels across
positions and adjacent pairs within a pass. Smoke mode uses eight passes,
a shorter boundary fixture, 1,024 rows per matched input and 16,384 streaming
rows. Each invocation gets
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

## What the first trial measured

The [first #576 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53207024670)
at `97514dd41` predates the three matched inputs. In its original streaming
corpus the service suffix fits in at most 59 bytes. That upper bound includes
a 13-byte name, two separators, four duration digits and a 40-byte message.
The two 64-byte implementations therefore always used their fallback paths.
The table gives median wall times over 24 passes and median paired ratios.

| Host | Word ms | Logical64 ms | Word / logical64 | Grouped256 / logical64 | Word control |
| --- | ---: | ---: | ---: | ---: | ---: |
| x64 EPYC 9V74 | 32.341 | 36.006 | 0.898× | 1.000× | 1.001× |
| ARM64 part 0xd84 | 36.598 | 40.743 | 0.910× | 0.990× | 0.999× |

The word implementation won every streaming pair on both hosts. On padded
boundaries, where the full block was always available, grouped256 / logical64
measured 1.002× on x64 and 0.999× on ARM64.

## Repeated comparison on matched messages

The [#577 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53209180395)
at `2051734b4` and [#579 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53214073540)
at `4bc9a4698` used matching input, expected output and executable digests
within each architecture. Both used Clang 22.1.8, x64 EPYC 9V74 and ARM64
part 0xd49. Each cell gives the median paired ratio from #577 followed by
#579, with 24 passes per run. Above one favors the denominator.

| Host | Input | Eligible / calls | Word / 128 | Word / logical64 | Word control |
| --- | --- | ---: | ---: | ---: | ---: |
| x64 | Streaming | 0 / 799,185 | 1.015 / 1.016 | 0.896 / 0.899 | 1.000 / 1.001 |
| x64 | Mixed | 43,628 / 65,467 | 1.016 / 1.013 | 0.930 / 0.936 | 1.000 / 1.002 |
| x64 | Extended | 65,392 / 65,467 | 1.015 / 1.018 | 0.937 / 0.944 | 0.999 / 1.004 |
| ARM64 | Streaming | 0 / 799,185 | 0.942 / 0.942 | 0.921 / 0.920 | 1.000 / 1.001 |
| ARM64 | Mixed | 43,628 / 65,467 | 0.954 / 0.957 | 0.911 / 0.908 | 1.003 / 1.003 |
| ARM64 | Extended | 65,392 / 65,467 | 0.953 / 0.961 | 0.902 / 0.907 | 0.997 / 1.004 |

**Keep the word scanner.** Even on extended messages, 64-byte scans
lost 46 of 48 pairs against words on x64 and all 48 on ARM64. The first
separator still falls within 16 bytes for ordinary service names. The
128-bit variant won all 48 streaming pairs on x64 but lost all 48 on
ARM64. It added 4,016 executable bytes on x64. Evaluate any 128-bit
follow-up specifically on x64 and check other CPU models before
considering dispatch.
