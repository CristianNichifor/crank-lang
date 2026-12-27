# Native streaming with a fixed memory limit

The [Linux x86-64 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52133579299)
ran [gzip](../../applications/gzip_tool/README.md) and
[SQLite batch imports](../../applications/sqlite_store/README.md) before
and after #387. The baseline was #386 (`7260bc48b`) and the candidate was
the #390 PR merge tree (`4f59e14fd`). Each checkout built its own release
programs on the same runner with Python 3.14.0, Clang 18.1.3 and SQLite
3.45.1. The comparison includes intervening compiler changes.

All application runs finished under a **24 MiB address-space limit**.
Gzip used level zero and 4 or 40 MiB of raw input. Python expanded the
compressed output and compared every byte. For expansion, Python supplied
the gzip stream and checked the raw result. SQLite imported 4,096 or 40,960
binary records into a new database. Python read back every row in key order
and checked the table name, key and value.

## Memory

The Crank allocation totals below were identical for both sizes and both
revisions. All twelve instrumented runs reported zero live bytes at exit.
The RSS columns show the largest process peak in the two timed runs at
each size, in KiB. RSS includes SQLite's allocator as well as Crank's.

| Workload | Crank allocations | Total bytes | Peak live bytes | Base RSS 1× / 10× | Candidate RSS 1× / 10× |
| --- | ---: | ---: | ---: | ---: | ---: |
| Compress | 12 | 762,064 | 762,032 | 2,480 / 2,608 | 2,572 / 2,584 |
| Expand | 10 | 216,080 | 216,048 | 2,212 / 2,204 | 2,204 / 2,204 |
| SQLite import | 4 | 65,584 | 65,568 | 5,264 / 5,236 | 5,236 / 5,240 |

## Throughput

Rates use submitted input bytes and elapsed time including process launch.
The two rounds ran the revisions in opposite order. Each cell gives median
MiB/s and the range. With two samples and substantial variation, the
results give limited evidence about speed.

| Workload | Size | Base | Candidate |
| --- | ---: | ---: | ---: |
| Compress | 1× | 135.37 (44.39–226.34) | 248.44 (235.32–261.57) |
| Compress | 10× | 179.62 (154.09–205.15) | 200.85 (200.59–201.11) |
| Expand | 1× | 165.76 (108.72–222.81) | 303.90 (255.73–352.08) |
| Expand | 10× | 162.48 (92.80–232.16) | 211.53 (190.32–232.73) |
| SQLite import | 1× | 30.05 (27.06–33.03) | 36.78 (32.26–41.31) |
| SQLite import | 10× | 25.91 (19.52–32.30) | 34.44 (34.08–34.79) |

The [CI guide](../guides/ci.md#native-streaming-comparison) describes how
to repeat the [benchmark](../../tools/bench/benchmark_streaming.py).
The measurements cover these file and batch workloads only.
