# CrankScope wide scan

This is the first column layout experiment for the [CrankBase proposal](../../docs/design/crankdb-design.md).
It compares [Crank](../bench_wide_htap.crk), [C](bench_wide_htap.c) and
[Rust](bench_wide_htap.rs) on the same generated integer data. It measures
whole processes, including startup, generation, filtering, scanning and output.
It does not measure storage I/O, concurrent updates or transaction latency.

On Linux with Python, Clang and rustc, run from the project root.

    python3 tools/bench/crankdb.py --profile smoke

The [driver](../../tools/bench/crankdb.py) builds temporary release executables,
checks page boundaries and invalid inputs, then rotates the starting language
each round. It reports raw wall times in nanoseconds, medians and verified
output as JSON. Use smoke (257 rows) for correctness and chunk (65,537 rows)
for a partial second chunk. The optional full profile processes 100 million
rows, or 1.2 TB of logical data per program per round. Each program reuses
a 3,072,000-byte page. No full table is stored. The hosted CrankScope workflow
runs smoke for relevant pull requests. Dispatch full manually for one round
as a scale check. Repeat on a controlled host before comparing performance.

Each program reads a positive decimal row count with no leading zeros,
terminated by LF. Each 65,536-row chunk contains pages of up to 256 rows,
with 1,500 columns at a fixed stride of 256 u64 cells. Zero-based row r
and column c contain (17r + 31c + 7) modulo 1,024. Column zero below 256
selects a row. The [oracle](../../tools/bench/crankdb_oracle.py) computes
the expected result from value frequencies independently of page traversal.
Every run must print seven decimal lines giving rows, columns, chunks, pages,
selected rows, the sum of all cells and the sum of selected cells weighted
by one-based column number.
