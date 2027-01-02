# Visible ASCII, newline and delimiter scans

For the matched grouped controls and whole-program comparison, see the
[portable 64-byte trial](#portable-64-byte-trial).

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
for every short-scan export before reporting any comparisons. It subtracts the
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

## Visible prefixes before and after mask packing

The [long scan on #496](https://github.com/CristianNichifor/crank-lang/actions/runs/52784331440)
favored the word implementation in all 15 size and alignment cases on
each host. The [short scan](https://github.com/CristianNichifor/crank-lang/actions/runs/52784585498)
also favored words. Each long entry is the median of 15 case medians.
Short entries are median times per scan. Each case used 12 passes.

| Linux host and measure | Word | 128 bits | 256 bits | Four 128-bit blocks |
| --- | ---: | ---: | ---: | ---: |
| x64 long, GiB/s | 14.406 | 2.252 | 1.818 | 2.167 |
| ARM64 long, GiB/s | 8.823 | 1.494 | 1.317 | 0.906 |
| x64 short, ns | 8.33 | 29.41 | 37.95 | 42.84 |
| ARM64 short, ns | 9.45 | 34.91 | 44.03 | 71.80 |

After adding packed byte masks, the [long scan on #509](https://github.com/CristianNichifor/crank-lang/actions/runs/52899529755)
favored the grouped control in all 15 x64 cases and the word scan in
all 15 ARM64 cases. The [short scan](https://github.com/CristianNichifor/crank-lang/actions/runs/52899664500)
favored 128-bit blocks on x64 and words on ARM64.

| Linux host and measure | Word | 128 bits | 256 bits | Four 128-bit blocks |
| --- | ---: | ---: | ---: | ---: |
| x64 long, GiB/s | 10.899 | 17.456 | 22.665 | 35.604 |
| ARM64 long, GiB/s | 12.374 | 7.886 | 7.892 | 7.896 |
| x64 short, ns | 11.87 | 11.06 | 11.64 | 11.85 |
| ARM64 short, ns | 9.10 | 12.60 | 14.16 | 14.82 |

Compare implementations within each run. These trials used different
runners from #496. On #509 both x64 hosts reported EPYC 9V74, while the
ARM64 long and short hosts reported CPU parts 0xd84 and 0xd49 respectively.
Keep the word default. Test the grouped path on x64 with mixed early
stops and application input before considering a size threshold.

## Newline counts and split checksums

Run the record trial separately from the visible-ASCII trials.

```sh
gh workflow run simd-scan.yml --ref dev -f records=true
```

The `newline_*` exports count LF bytes. The `split_*` exports sum the
one-based byte positions of commas modulo 2⁶⁴. For example, `a,,b,`
has a checksum of 10. The checksum exercises delimiter discovery without
allocating fields. Each family compares a scalar source loop with 128,
256 and grouped 4 × 128 implementations.

The newline family additionally measures `newline_count_128` and
`newline_count_256`. These pass an equality comparison directly to
`simd_mask.count`. Compare each with `newline_128` or `newline_256`, which
extracts mask bits and counts them with `int.count_ones`. Each family
balances export position and immediate neighbours over 12 timed passes.

Both the PR smoke run and the record trial check 903 cases against Python
answers. They cover lengths from zero through 65, adjacent delimiters,
empty and full masks, first and last matches, a single match at each
position across two 64-byte groups and a checksum larger than 32 bits.
Matching bytes immediately before and after each slice must not contribute.

The manual trial repeats `north,west,,42,valid` followed by LF. The odd
record length moves delimiters through every lane. The final two bytes of
each input are a comma and LF. Sizes, address offsets and 12-pass ordering
follow the long-buffer experiment. Each native call must return the expected
answer, including timed calls. The `crank.simd-scan.records.v1` report
includes per-family orders, verified answers, raw times, throughput and
median paired scalar time divided by candidate time.

## Inspect the measured library

Each workflow run saves a separate `simd-scan-code` artifact per host.
Match the module SHA-256 in `exports.json` with that in `simd-scan.json`.
The capture checks the measured library's hash before collecting linked
disassembly in `module.asm`. The JSON lists symbol sizes and static call
sites within each exported function. Follow jumps and calls into helpers
in the disassembly to understand the hot loop. The static counts exclude
tail jumps and do not estimate dynamic instruction counts.

## Compare two compiler revisions

Pull requests that change the C backend, byte mask helper or scan driver run a
four-pass smoke comparison on 64 KiB inputs at offsets 0 and 1. For the
full 12-pass comparison at all record sizes and offsets, add a base
revision to the manual workflow. Use the same commit for both revisions
to measure run-to-run noise.

```sh
gh workflow run simd-scan.yml --ref dev -f records=true -f base=4c2ab07d8df92d5a29aba873db8167ba6960bb0c
```

The [paired driver](../../tools/bench/simd_scan_pairs.py) builds the
candidate checkout's kernel file with both compilers in separate output
directories. The base checkout can lack the benchmark entirely. Each compiler
uses its own bundled library and must support the kernel's Crank operations.
An incompatible compiler fails the comparison. The two builds run on the same
host, in the same process, on the same buffer. Both pass the Python
checks before timing. Each pass measures each export back to back across
revisions, reversing revision order on the next pass. Each scalar export
serves as a control for changes outside vector code.

Find `matched/pairs.json` in the `simd-scan-code` artifact. It records both
revisions, kernel and module hashes, compiler flags, buffer hashes, orders,
verified results and raw samples. Compare each module hash with the
corresponding `matched/base/exports.json` or `matched/candidate/exports.json`.
The ratio is the median of base time divided by candidate time for the
same export in each pass. A ratio above one favors the candidate.
For count-only kernels, `materialized_over_count` also compares both
source forms within each revision at the same width, offset and size.
A ratio above one favors direct counting.
Repeat beyond smoke runs and check scalar controls before attributing
any difference to mask packing.


## Mixed early stops

The paired workflow also passes `--mixed` to the driver. This reuses the
two libraries above and writes the `mixed` section in `matched/pairs.json`.
Each native call scans a packed batch and writes a prefix length for each
field. Cumulative end offsets bound individual fields. Starts within a
batch vary with field length. The first field starts at offset 0 or 1
modulo 64 for smoke, and 0, 1, 15, 31 or 63 for manual comparisons.

- `log-service` uses the seeded [log-summary input](../../tools/bench/benchmark_programs.py),
  including malformed lines. Each field starts after the second space and
  retains the duration and message when present. Short service names can
  terminate a scan well before the end of the line.
- `synthetic-tail` mixes visible prefixes of length 0 through 128 with
  varying suffixes and unterminated fields. It exercises grouped loads
  even when the log fields are too short.

Before timing, every implementation checks 3,598 fields covering all byte
values and stops around lane boundaries. Each dataset uses 1,024 fields
for smoke and 16,384 for manual comparisons. The [driver](../../tools/bench/simd_scan_mixed.py)
checks every returned length against Python after every call, verifies
input and boundary integrity, and records raw batch times and hashes.
Median ns/field includes loop overhead and output writes. The paired
speedup compares compilers. Within each build, `word_over_variant` is the
median per-pass ratio of word time to variant time. Values above one
favor the variant. Check `eligible_for_grouped_load` before interpreting
a grouped result, since fields shorter than 64 bytes use the 128-bit
fallback.

### Matched early stops on #529

The [12-pass run](https://github.com/CristianNichifor/crank-lang/actions/runs/53019850598)
compared `2586c0801` with `9835f2880`. Both compilers produced identical
module hashes on each host. Cross-revision differences measure timing
variation. The table compares implementations within the candidate build
in ns/field, taking the median of the five offset medians.

| Host | Dataset | Word | 128 bits | 256 bits | Four 128-bit blocks |
| --- | --- | ---: | ---: | ---: | ---: |
| x64 Xeon Platinum 8370C | log-service | 5.027 | 2.306 | 10.311 | 3.165 |
| ARM64 part 0xd49 | log-service | 2.931 | 2.612 | 8.932 | 3.486 |
| x64 Xeon Platinum 8370C | synthetic-tail | 19.208 | 17.849 | 18.082 | 17.363 |
| ARM64 part 0xd49 | synthetic-tail | 13.950 | 18.369 | 18.742 | 18.824 |

On log fields, 128 bits beat words in 60 of 60 paired passes on x64
and 57 of 60 on ARM64. Of 16,384 fields, 16,376 stopped before byte
offset 16 and eight had no terminator. None reached 64 bytes, so the
grouped export always used its fallback. On synthetic tails, 13,592
fields allowed grouped loads. Grouping beat words in 59 of 60 passes
on x64 and zero on ARM64.

Keep word dispatch. Test the 128-bit path next in end-to-end
`log-summary` runs on both architectures. These packed batches exclude
line parsing and aggregation, and the synthetic results give no common
threshold for switching to grouped scans.

## Whole-program log-summary trial

Run the [native application comparison](../../tools/bench/simd_scan_log.py)
on the hosted Linux x64 and ARM64 runners.

```sh
gh workflow run simd-scan.yml --ref dev -f log_summary=true
```

The driver copies [log-summary](../../applications/log_summary/README.md)
into two temporary projects. Both build at the same revision with
`--target native --release`. One keeps the word scan. In the other,
`name_end` uses the checked 16-byte `visible_end` from [main.crk](main.crk)
and maps load failure to a malformed service. The parser still checks
separators and the service length. The installed library and application
keep the word implementation.

Both binaries must match the [Python oracle](../../applications/log_summary/oracle.py)
on every standard log-summary case before sampling. The driver also
checks status, exact output and empty stderr on every timed run. It times
the standard 500, 20,000 and 800,000-line inputs plus 20,000 synthetic
records with service lengths around lane boundaries, invalid bytes and
the 64-byte limit. Each sample starts a new process with a regular file
as stdin. Wall time includes startup, input, parsing, aggregation,
sorting and output. File creation and validation happen outside timing.

Pull requests run four passes for smoke. Manual runs use twelve. Each
pass pairs the word and SIMD executables and independently pairs two
runs of the same word executable. Every four passes balance all four
positions. See `log-summary.json` in the `simd-scan-code` artifact for
build and input hashes, executable sizes, raw nanoseconds and order.
A median paired word/SIMD ratio above one favors SIMD. Compare the
same-binary ratio with one to gauge variation. Repeat on independent
hosts and check small inputs and binary size before changing dispatch.

### Whole-program results on #538

**Keep the word scan.** In the [12-pass run](https://github.com/CristianNichifor/crank-lang/actions/runs/53047995270)
at `44f0614b6`, both builds passed all 15 oracle cases on both hosts.
The table shows median paired ratios, with SIMD wins out of 12 in
parentheses. The control compares two runs of the word binary.

| Input | x64 EPYC 7763 word/SIMD | Control | ARM64 part 0xd49 word/SIMD | Control |
| --- | ---: | ---: | ---: | ---: |
| Small | 0.992 (5) | 0.993 | 0.989 (5) | 0.982 |
| Medium | 1.007 (9) | 1.017 | 0.952 (0) | 0.995 |
| Large | 0.998 (3) | 0.999 | 0.936 (0) | 0.998 |
| Boundaries | 0.996 (5) | 0.988 | 0.977 (0) | 0.998 |

The only median gain, x64 medium, was smaller than the control shift.
On ARM64, SIMD lost every medium, large and boundary pair. Large median
wall time rose from 42.65 to 45.45 ms there. SIMD added 2,296 bytes on
x64 and 2,984 on ARM64. The packed-field wins from #529 did not carry
through to a consistent application gain on these runners.

## Verify native instructions

The workflow selects LLVM 22 on both hosts before building the scan kernels.
A [separate probe](../../tools/checks/simd_native_probe/masks.py) disables
inlining and automatic vectorization to inspect individual operations. It
requires packed comparisons and byte mask extraction in the same function,
then checks scalar and vector results against a C oracle with UBSan.
Each host saves both disassemblies and the probe report in its
`simd-mask-probe` artifact. The probe verifies instruction selection in
isolation. Use the linked library disassembly to inspect the timed loops.

## Packed byte masks on #498

The [12-pass hosted trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52870976708)
compiled the same record kernels with `aa654051b` and `7a11c1b2b` on each
runner. Each build passed 903 preflight probes. Each cell below gives the
median of 15 case speedups across three buffer sizes and five alignments.
Each case uses the median of paired base time divided by candidate time.
The 256-bit throughput column gives the median of candidate case medians.

| Host and operation | Scalar | 128 | 256 | Four 128-bit blocks | 256-bit throughput (GiB/s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| x64 newline count | 1.000× | 2.155× | 3.417× | 3.581× | 12.639 |
| x64 comma checksum | 1.000× | 1.811× | 2.156× | 2.141× | 6.437 |
| ARM64 newline count | 1.001× | 1.914× | 2.176× | 3.100× | 10.535 |
| ARM64 comma checksum | 1.000× | 1.324× | 1.369× | 1.596× | 5.340 |

The x64 runner used an AMD EPYC 9V74. Its shared library shrank from
66,552 to 61,920 bytes. The ARM64 runner reported CPU part 0xd84 and its
library grew from 75,016 to 76,024 bytes. These comparisons cover the
original record exports before adding the direct count experiment.
The grouped export still uses four 128-bit blocks. This trial leaves the
visible-prefix implementation and the 512-bit decision unchanged.

## Direct byte counts on #507

The [12-pass hosted trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52895566594)
built the same kernels with #506 (`2f3dd9a3e`) and #507 (`bcc53a7e8`) using
Clang 22.1.8. Both builds passed 903 preflight cases on each host. Each
number below is the median of 15 case medians over three sizes and five
offsets. The two ratios answer different questions.

- **Compiler change** divides #506 time by #507 time for the same
  `newline_count_*` export.
- **Source forms** divides `newline_*` time by `newline_count_*` time at
  the same width on #507. The former extracts a mask and counts its bits.
  The latter passes the equality result directly to `simd_mask.count`.

Both ratios pair samples by pass before taking medians. Throughput is in
GiB/s for the direct-count export on each revision.

| Host | Width | #506 | #507 | Compiler change | Source forms |
| --- | ---: | ---: | ---: | ---: | ---: |
| x64, AMD EPYC 9V74 | 128 | 10.222 | 10.135 | 0.998× | 1.000× |
| x64, AMD EPYC 9V74 | 256 | 16.289 | 39.883 | 2.441× | 2.449× |
| ARM64, CPU part 0xd49 | 128 | 8.527 | 11.552 | 1.353× | 1.357× |
| ARM64, CPU part 0xd49 | 256 | 10.946 | 23.684 | 2.157× | 2.154× |

Direct 256-bit counts improved in all 15 cases per host. The scalar
newline control measured 1.000× on both. For the 256-bit materialized
mask, the compiler change measured 1.000× on x64 and 1.002× on ARM64.
The comma checksum still needs lane positions. Its 256-bit ratios were
1.000× and 0.999× respectively. The shared libraries shrank from 67,496
to 66,568 bytes on x64 and from 81,712 to 80,688 bytes on ARM64.

The linked x64 loop for `newline_count_256` combined the two 16-byte
comparisons with `paddb` and reduced them with `psadbw`. The 128-bit
loop still used `pmovmskb` and showed no clear improvement. On ARM64 the
256-bit loop used one `addv` in place of two mask reductions followed by
a bit count and another reduction.

For the grouped control, compare the original mask-producing kernels
within #507. Four 128-bit blocks took 1.120× the 256-bit time on x64
and 1.217× on ARM64 for newline counts, and 1.619× and 1.699× for comma
checksums. These ratios use the same paired medians. The trial has no
grouped direct-count kernel. It cannot establish a benefit from a
[512-bit type](../../docs/design/wider-simd.md#batch-3-decide-on-512-bits).

## Portable 64-byte trial

Run the [native SIMD scan workflow](../../.github/workflows/simd-scan.yml)
on a single revision. The wide option measures the
[newline kernels](../simd-wide/main.crk), the [whole log-summary
program](application.md) and [search](#counting-newlines-in-search)
on the same hosted Linux machine per architecture.

```sh
gh workflow run simd-scan.yml --ref dev -f wide=true
```

Both kernel families return the exact newline count. `count_*` calls
`simd_mask.count` directly on byte equality where applicable. `mask_*`
extracts positions and then counts the bits. These are source forms.
An optimizer may produce the same instructions for both.

| Suffix | Work per full iteration |
| --- | --- |
| `scalar` | Plain byte loop or a scalar 64-bit mask |
| `128`, `256` | One 16-byte or 32-byte block |
| `4x128`, `2x256` | Four 16-byte or two 32-byte blocks |
| `wide` | One private record containing two 32-byte blocks |

The [driver](../../tools/bench/simd_scan_wide.py) checks dense and sparse
matches, empty slices, short tails and isolated matches before timing.
Each timed call reads 67 bytes, 64 KiB or 4 MiB plus three bytes at offsets
0, 1, 15, 31 and 63 from a 64-byte boundary. Inputs are reused. The small
case includes the cost of one Python `ctypes` call. Process CPU time also
includes clock reads. These timings do not establish cold-memory bandwidth.

Each of 24 passes includes two repeats of the same 256-bit export in
each family. Compare their variation against the paired speedups. The
job summary divides 256-bit time by each candidate time within a pass,
then takes the median. The separate Grouped/Wide column divides `2x256`
time by `wide` time in each pass to isolate the record representation.

In the `simd-scan-code-*` artifact, `wide/wide.json` contains the host,
compiler flags, source and binary hashes, input checks, pass order, wall
and CPU samples, medians and nearest-rank p95. Match the binary hash in
`wide/exports.json` before inspecting `wide/module.asm`. Follow jumps and
calls from wrappers into the actual loop. Keep x64 and ARM64 results
separate and apply the [application decision](../../docs/design/wider-simd.md#application-decision)
before proposing a language change.

## Counting newlines in search

The [search trial](../../tools/bench/simd_scan_search.py) runs the existing
[command-line application](../../applications/search/README.md) as
`program needle corpus.txt`. The default path counts LF bytes in complete
nonmatching lines before each reported match to compute the line number.
The `--count` option takes a different path and would skip this operation.
Each run includes process startup, file reads, matching, UTF-8 column
calculation, formatting and writing all matching lines. Input files are
reused. The streaming case describes large gaps between matches in a file
read into memory.

[Isolated copies](../../tools/bench/simd_scan_search_source.py) preserve
the application manifest, permissions and CLI. Each copy pins its own
matching collection. For the ten newline comparisons only the implementation
of `matching.find.count_newlines` varies. The [literal search
trial](#literal-search-filters) holds this counter fixed.

| Arm | [LF counter](search.crk) |
| --- | --- |
| `scalar` | Frozen scalar loop from #579, compiled with normal release optimization |
| `word` | Compare eight bytes in a word and count matching high bits |
| `simd128`, `simd256` | Direct equality counts on 16 bytes or the [actual search implementation](../../applications/search/matching/find.crk) on 32 bytes |
| `grouped256`, `logical64` | Two 32-byte loads, independent or in a private record |
| `mask128`, `mask256`, `mask_grouped256`, `mask_logical64` | Same widths with explicit mask extraction before counting |

The [independent oracle](../../tools/bench/simd_scan_search_inputs.py)
checks exact stdout, empty stderr and exit status on every invocation.
Before timing it tests an empty file, an unmatched query, a late NUL byte,
UTF-8 columns, CRLF, repeated matches, a missing final LF and gaps on both
sides of each vector boundary. An unsuccessful search with empty output
must return 1. The input digest must stay unchanged.

For each corpus, `coverage` reports the number of LF counter calls, how many
have at least 32 or 64 bytes, and the total bytes in those gaps. Matching lines and
the unmatched suffix after the last result never enter the counter.
Short and dense cases have no complete 32-byte block. Mixed gaps include
sizes below 32, from 32 to 63 and above 63. In sparse and streaming cases, at least half the input bytes
must reach the counter. This distinguishes a fast kernel from its effect on
the total application time.

Read `search/search.json` in the same artifact as the other trials.
Each of the five cases in `cases` has 24 balanced passes over the ten executables and two repeats
of the frozen scalar loop. Wall and child CPU samples are separate from three
peak RSS probes per label. Each `paired_speedup` divides baseline time by
candidate time within a pass before taking the median.

- `vs_scalar` uses the frozen scalar executable as baseline.
- `grouped_vs` and `logical64_vs` use the named arm as baseline and the
  grouped or private representation as candidate.
- `direct_vs_mask` divides explicit mask time by direct count time.
- `control` compares the two repeats of the same scalar executable.

The `crank.simd-scan.search.v2` report identifies `simd256` as production.
The driver checks the production source digests against the working tree
and rejects a trial-only scanner in this executable. In the earlier v1
report, `scalar` was production and `simd256` used an experimental helper.
Keep those two implementations distinct when comparing runs.

The v2 `dense_tail` section holds 120 additional balanced passes of the
dense case with scalar, production, grouped loads and a repeat of scalar.
Each of the 8,192 gaps contains zero or two bytes. Every invocation still
checks the complete output. Read `p95_over_scalar` as the arm's wall p95
divided by scalar wall p95. A ratio above one means a slower tail. This
uses the 114th sorted sample per arm. The paired median speedup is reported
separately. Compare the repeat's p95 with scalar to gauge tail variation.
Smoke mode uses only four extra passes and cannot qualify latency.

New v2 reports also include `block_tail` for `dense_blocks`. This trial
keeps 8,192 reports while ensuring that every LF count enters the vector
loop. Gaps cycle from 64 to 95 bytes. Each has two newlines, the first
rotating across all 64 lanes and the last ending the gap. Production
processes two 32-byte blocks. Both `grouped256` and the private `logical64`
record process the same bytes in one iteration. All three have identical
scalar tails of 0 to 31 bytes. The driver checks the gap lengths and call
count before timing, then checks every output byte on every run.

The 120 balanced passes include `repeat256`, a second run of production.
Under `vs_production`, `paired_speedup` is the median production time
divided by arm time within each pass. `p95_over_production` divides the
arm's wall p95 by production's wall p95. `paired_ratio_p95` takes the
p95 of arm time divided by production time within each pass. Both tail
ratios rise above one for a slowdown. Check the repeat for noise and the
grouped counter for gains from loop stride alone. Smoke mode has only
64 reports and four passes. This trial uses portable 256-bit loads and
cannot establish native 512-bit throughput.

Inspect `search/<arm>.asm` for the actual linked loop and compare executable
sizes in `builds`. A full application gain over the existing loop warrants
repeating the comparison on that architecture. A gain shared by grouped
loads and the private record does not establish a need for a new vector type.

### Search results on #579

The [first full run](https://github.com/CristianNichifor/crank-lang/actions/runs/53214073540)
at `4bc9a4698` used Clang 22.1.8 on an x64 EPYC 9V74 and an ARM64 part
0xd49. All ten executables passed all nine input checks on each host.
The columns give median paired scalar time divided by candidate time
over 24 passes. Above one favors the candidate. The last column compares
two runs of the scalar executable.

| Host | Input | Gaps ≥64 bytes / calls | Word | Direct 128 | Direct 256 | Grouped 256 | Logical 64 bytes | Control |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | Short | 0 / 2 | 0.984 | 0.992 | 0.999 | 0.993 | 0.978 | 1.018 |
| x64 | Dense | 0 / 8,192 | 0.998 | 0.997 | 1.004 | 0.999 | 1.004 | 0.998 |
| x64 | Mixed | 1,536 / 2,048 | 1.013 | 1.070 | 1.086 | 1.083 | 1.087 | 0.991 |
| x64 | Sparse | 512 / 512 | 1.062 | 1.224 | 1.310 | 1.319 | 1.311 | 0.996 |
| x64 | Streaming | 128 / 128 | 1.073 | 1.282 | 1.417 | 1.438 | 1.436 | 0.998 |
| ARM64 | Short | 0 / 2 | 1.005 | 1.014 | 1.009 | 1.002 | 1.005 | 1.008 |
| ARM64 | Dense | 0 / 8,192 | 0.989 | 0.997 | 0.999 | 0.979 | 0.985 | 0.994 |
| ARM64 | Mixed | 1,536 / 2,048 | 1.077 | 1.105 | 1.098 | 1.097 | 1.098 | 0.995 |
| ARM64 | Sparse | 512 / 512 | 1.248 | 1.313 | 1.392 | 1.388 | 1.384 | 0.997 |
| ARM64 | Streaming | 128 / 128 | 1.335 | 1.433 | 1.522 | 1.550 | 1.542 | 0.997 |

The streaming counter processed 9,162,235 of 9,164,301 input bytes.
Direct 256 won every streaming pair against scalar on both hosts.
Explicit mask extraction took 1.036× the direct 256 time on x64 and
1.069× on ARM64. The table shows streaming medians except for wall p95.

| Host | Counter | Wall ms | Wall p95 ms | CPU ms | Peak KiB | Executable bytes |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| x64 | Scalar | 9.655 | 10.338 | 9.543 | 10,212 | 156,352 |
| x64 | Direct 256 | 6.798 | 7.256 | 6.704 | 10,212 | 161,112 |
| x64 | Grouped 256 | 6.712 | 7.143 | 6.619 | 10,212 | 161,784 |
| ARM64 | Scalar | 10.751 | 11.089 | 10.598 | 9,840 | 168,504 |
| ARM64 | Direct 256 | 7.041 | 7.308 | 6.895 | 9,824 | 172,344 |
| ARM64 | Grouped 256 | 6.989 | 7.301 | 6.846 | 9,840 | 174,656 |

**Follow-up.** The v2 comparison measures a single direct 32-byte counter
with a scalar path for short gaps against the original scalar loop and grouped loads.
Direct 256 divided by grouped time was just 1.013× on x64 and 1.006× on
ARM64 over streaming pairs. Grouped time divided by the private record
time was 1.002× and 0.994×. The smaller single-block implementation
captures most of the benefit. Dense x64 wall p95 rose from 1.244 to
1.490 ms in this trial even though no gap filled a block. That observation
prompted a longer dense comparison.

### Literal search filters

The [#601 dense block trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53296082138)
measured a median paired speedup of 1.000× on x64 and 1.013× on ARM64
for a private 64-byte LF counter over production. The separate `filters`
comparison keeps the production 32-byte LF counter and changes where
[the matcher](../../applications/search/matching/find.crk) looks for a
literal. The application still performs all its usual I/O and formatting.

- `simd256` and `repeat256` run the same production executable, which
  checks eight possible starting positions at a time.
- `find16` and `find32` compare the first byte across 16 or 32 positions.
  They load the corresponding last bytes only when a first byte matches.
  [The filter](search.crk) checks candidates in ascending order against
  the whole literal. It hands the first untested position to the original
  word and scalar loops. Both vector loads must fit completely.

Each input has its own balanced ordering, wall and CPU samples and
`vs_production` ratios. Dense and dense block inputs each get 120 passes.
Short, mixed, sparse, streaming, collisions and absent each get 24.
Collisions repeatedly match both endpoints of `needle` with `neadle`,
then place a real match at each lane offset. Absent checks a complete
unsuccessful scan, including status 1 and empty output. Compare both
paired medians and p95 against the repeat before changing defaults.

### Integrated search results on #582

**Keep the single 32-byte counter and its scalar tail.** In the
[hosted run](https://github.com/CristianNichifor/crank-lang/actions/runs/53222701458)
at `0df0ed4ae`, it beat the frozen scalar loop in all 24 pairs on mixed,
sparse and streaming inputs on both hosts. All nine input and expected
output digests matched #579, as did the scalar executable digest on each
architecture. Clang remained at 22.1.8. The x64 host changed from an EPYC
9V74 to an EPYC 7763. The ARM64 host again reported part 0xd49. Compare
times within each host.

Each cell gives a median paired ratio from `search/search.json`. Above one
in the scalar / production column favors the integrated counter. Above one
in the production / grouped column favors two 32-byte loads per iteration.
The control repeats the scalar executable.

| Input | Gaps ≥32 bytes / calls | x64 scalar / production | ARM64 scalar / production | x64 production / grouped | ARM64 production / grouped | x64 control | ARM64 control |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | 0 / 2 | 1.001 | 0.993 | 0.993 | 1.003 | 1.000 | 1.015 |
| Dense | 0 / 8,192 | 0.997 | 0.985 | 1.003 | 0.997 | 1.000 | 1.003 |
| Mixed | 1,757 / 2,048 | 1.091 | 1.107 | 0.995 | 0.988 | 0.995 | 1.007 |
| Sparse | 512 / 512 | 1.291 | 1.378 | 1.016 | 1.006 | 0.999 | 1.006 |
| Streaming | 128 / 128 | 1.395 | 1.540 | 1.017 | 1.021 | 1.008 | 0.994 |

On streaming input, median wall time fell from 11.458 to 8.199 ms on x64
and from 10.653 to 6.919 ms on ARM64. Median child CPU time fell from
11.333 to 8.095 ms and from 10.507 to 6.788 ms respectively. Median peak
RSS was unchanged at 10,084 KiB on x64 and moved from 9,840 to 9,836 KiB
on ARM64. The integrated executable added 2,552 bytes on x64 and 1,088 on
ARM64 over scalar. Grouped loads added a further 2,880 and 5,064 bytes
for a small streaming advantage that disappeared on mixed input.

The separate `dense_tail` comparison used 120 passes per executable.
All gaps were shorter than 32 bytes. Values below are wall times in ms.

| Host | Scalar median | Production median | Scalar p95 | Repeated scalar p95 | Production p95 | Grouped p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | 1.2411 | 1.2445 | 1.3137 | 1.3151 | 1.2989 | 1.3006 |
| ARM64 | 1.1841 | 1.1969 | 1.2495 | 1.2482 | 1.2657 | 1.2621 |

The earlier x64 p95 increase did not recur in this longer comparison.
ARM64 dense p95 increased by 1.3% (16 µs), with a paired scalar / production
median of 0.983. Track this small cost separately. Test an early return for
short gaps if it recurs, keeping the long-gap measurements as controls.
