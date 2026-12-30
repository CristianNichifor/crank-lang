# Visible ASCII prefix experiment

Each short-scan export in [main.crk](main.crk) takes a `u64` round count and returns
the sum of the visible prefix lengths as a `u64`. A visible byte lies
between `!` and `~`, inclusive. The first other byte ends the scan.

| Export | Implementation |
| --- | --- |
| `scan_word` | Current `bytes.visible_ascii_end` with eight-byte words |
| `scan_128` | 16 byte lanes and the first matching mask lane |
| `scan_256` | 32 byte lanes and the first matching mask lane |
| `scan_4x128` | Four 16-byte blocks combined into a 64-bit stop mask, then the 16-byte scan for any remainder |

The last row measures grouping existing 128-bit operations. It uses no
512-bit type. The vector widths describe source values. Emitted code
can use narrower operations or scalar instructions.

The scan starts one byte into a 68-byte array. Each round puts a space
at a different position in the remaining 67 bytes and restores the byte
after scanning. Round `i` has prefix length `(33 * i) % 67`, starting at
zero. One cycle visits every possible stop position and sums to 2,211.
The last three bytes exercise partial vectors. The short input measures
early exits and tails. The long-buffer trial below measures sustained throughput.

## Reproduce

From the repository root, run the focused tests and opt-in count check.
The profiler requires Node and uses the existing Direct Wasm compiler.

```sh
./crank fmt --check benchmarks/simd-scan/main.crk
./crank check benchmarks/simd-scan/main.crk
./crank test benchmarks/simd-scan/main.crk --backend interpreter
python3 benchmarks/simd-scan/check_counts.py
```

The [count check](check_counts.py) validates 0, 7, 67 and 134 rounds
for every export before reporting any comparisons. It subtracts the
67-round profile from the 134-round profile and divides by 67. Counts
include the moving stop, loop control and checksum work. A ratio below
one means fewer executed Wasm instructions than the word scan. Measure
elapsed time separately before changing the library implementation.

## Native short-input results

The [#495 smoke run](https://github.com/CristianNichifor/crank-lang/actions/runs/52775442334)
at `509228827` checked 6,707 scans per export in each of four paired
passes. Every result was 221,391. Median times in nanoseconds per scan
include moving and restoring the stop and computing the sum.

| Linux runner | Word | 128 | 256 | 4 × 128 |
| --- | ---: | ---: | ---: | ---: |
| x64, AMD EPYC 9V45 | 7.93 | 18.14 | 24.95 | 24.54 |
| ARM64, CPU part 0xd49 | 9.55 | 35.20 | 33.85 | 70.98 |

The word scan won all 24 paired comparisons. Keep it as the short-input
baseline. These four passes per host cannot establish which approach wins
when the entire input must be scanned. For a longer moving-stop run, use
the [workflow](../../.github/workflows/simd-scan.yml) with default settings.

## Native long buffers and alignment

Request the long-buffer trial manually on hosted x64 and ARM64 Linux.

```sh
gh workflow run simd-scan.yml --ref dev -f long_buffers=true
```

The [driver](../../tools/bench/simd_scan.py) passes a prepared slice to
`long_word`, `long_128`, `long_256` and `long_4x128`. Each timed call scans
the full input once. The inputs are 64 KiB and 4 MiB of visible bytes,
plus 4 MiB and three bytes with a stop at the very last byte. For each
size, the driver selects addresses at offsets 0, 1, 15, 31 and 63 from a
64-byte boundary in the same allocation. It checks an early stop at
index 63 and the expected full result before timing each case. Every
timed call must also return the expected visible prefix length.

Twelve passes balance each export's position and immediate predecessor.
The `simd-scan.json` artifact for this mode uses `crank.simd-scan.long.v1`.
It records actual addresses modulo 64, verified prefix lengths, pass
order and raw times. The summary gives median GiB/s using all bytes
examined, including the final stop, and median paired speedup (word
time divided by candidate time in each pass). A value above one favors
the candidate. Compare like sizes and offsets on each architecture.
The measurements include one host call per buffer and reuse warm data.
They exclude allocation, filling and compilation. They do not measure
cold-memory bandwidth or prove that a particular SIMD instruction ran.

## Before optimizing checked transfers

The [12-pass hosted run](https://github.com/CristianNichifor/crank-lang/actions/runs/52780145700)
on `edd7deec0` measured these medians in nanoseconds per short scan.
All four exports returned the expected sum on both hosts.

| Host | Word | 128 bits | 256 bits | Four 128-bit blocks |
| --- | ---: | ---: | ---: | ---: |
| x64 | 6.86 | 21.51 | 28.42 | 30.04 |
| ARM64 | 9.34 | 35.02 | 33.81 | 70.31 |

The existing word scan won on both hosts. Keep that implementation for
short prefixes. The four-block control measures grouped loads and mask
assembly. It cannot predict how native 512-bit code would perform.
