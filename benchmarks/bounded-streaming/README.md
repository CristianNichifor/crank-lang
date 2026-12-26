# Bounded streaming

| Path | Buffering | End and failure handling |
| --- | --- | --- |
| SQLite batch import | `store_cli/input.crk` reads stdin through `core:io` in 64 KiB blocks. It finds line breaks with `core:bytes` and compacts partial lines as needed. Its line-length guard limits growth. | EOF may terminate the last record. An invalid record, failed read or failed statement stops the batch and triggers rollback. Each record is parsed and applied while its bytes are available. |
| gzip expansion | One 64 KiB input block feeds the existing gzip reader. The reader retains codec state and provides output to the file, stdout or discard target. | The gzip reader checks truncation and trailers. Each write finishes before the next read. An incomplete named output is discarded. |
| Chunked HTTPS response | An 8 KiB head buffer keeps bytes read past the header. The existing HTTP chunk parser then uses a 4 KiB input block and a 4 KiB decoded block. | The terminal chunk ends the response. EOF before it is truncation. Transport deadlines and output errors propagate and the launcher only publishes a named output after success. |

Gzip expansion and chunked HTTPS share `core:io_chunks.read`. It lends caller-owned scratch to the reader and gives each filled prefix to the decoder before another read. A zero-byte read delivers one EOF. The decoder owns framing and output policy, and either callback can stop the loop with its application error. The SQLite import already has a shared line reader and takes each complete line into a transaction, so it continues to use that API.

## Reproduce the measurement

Use a Linux checkout at J1 (`7c5b6a693`) as the baseline and a checkout with the shared reader as the candidate. The benchmark builds both with native release optimization and allocation profiling. It measures gzip expansion of stored members and HTTPS on a local socket pair with 16 KiB HTTP chunks, all draining to `/dev/null`. The timed interval includes guest startup and HTTPS includes the handshake. Compilation, test file creation and certificate generation are outside the timed interval.

```sh
python3 benchmarks/bounded-streaming/measure.py /path/to/j1-checkout
```

Each row reports median decoded throughput over seven processes. The peak heap and allocation counts are from Crank's native allocation hook. Maximum RSS from GNU `time` includes the guest's stack and native libraries, including OpenSSL.

## Native results

Linux x86-64 on AMD EPYC Rome, with Clang 22.1.8 and OpenSSL 3.0.13. The benchmark was pinned to two CPUs. The candidate was `dd919f479`.

| Application | Decoded MiB | Before MiB/s | After MiB/s | Allocations, each version | Peak heap bytes, each version | Maximum RSS KiB, each version |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| gzip expansion | 8 | 474.4 | 463.4 | 6 | 215,968 | 2,048 |
| gzip expansion | 80 | 691.3 | 681.9 | 6 | 215,968 | 2,048 |
| Chunked HTTPS | 8 | 234.7 | 235.3 | 5 | 1,048,656 | 7,424 |
| Chunked HTTPS | 80 | 471.3 | 482.6 | 5 | 1,048,656 | 7,424 |

The tenfold increase left allocation counts, peak heap and maximum RSS fixed. Median throughput changed by −2.3% and −1.4% for gzip and +0.3% and +2.4% for HTTPS in this run.

## Portable count gate

[main.crk](main.crk) counts newline bytes and total bytes through the same
reader with a 31-byte buffer. The Direct Wasm and Clang Wasm suites in
`tools/bench/bench_changed.py` check complete input consumption and the two
counts on 1,027 bytes, including an unterminated final line.
