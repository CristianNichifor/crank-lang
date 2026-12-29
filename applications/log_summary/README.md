# Log summary

```sh
./crank build applications/log_summary/main.crk --target native --release -o outputs/log-summary
outputs/log-summary/program app.log
./crank run applications/log_summary/main.crk < app.log
```

The program reads the file it is given, or standard input without one, and
prints a row per service, busiest first and then in order of appearance:

```text
service     count    errors       mean ms      max ms
billing         2         1          99.5         124
auth            1         0           9.0           9
malformed lines: 1
  line 5: duration: bad character
```

A line is `time level service duration message`, separated by spaces or tabs;
LF and CRLF both end it. The time has the shape `YYYY-MM-DDTHH:MM:SSZ` (its
ranges are not checked), the level is `DEBUG`, `INFO`, `WARN` or `ERROR`, the
service is 1 to 64 printable ASCII characters, the duration is whole
milliseconds below 2^32, and the message is not empty. Blank lines are skipped
but numbered. Other lines are counted as malformed, and the first five are
listed. The mean is rounded half up to a tenth.

Input is read in chunks of 64 KiB, so memory depends on the number of services
and not on the length of the log. A line that does not fit a chunk with its
newline is malformed. If the input cannot be read, the cause goes to standard
error and the status is 1. `crank run` takes the file after `--`:
`./crank run applications/log_summary/main.crk -- app.log`.

[`core:lines`](../../docs/reference/lines.md) reads lines from any `Source`.
`entry.crk` parses one and `main.crk` adds up and prints. Each service
name lives once in the map, alongside its counters. After reading the
last line, the report borrows [key and value pairs](../../docs/reference/map.md#iteration)
and sorts just the counts and cursors. No service is removed, so the
cursors preserve first appearance when counts tie.

`oracle.py` is the Python reference model, and
the [C, Rust, Go, Zig, Blood and Goose ports](../../benchmarks/programs/log-summary) implement
the same streaming contract.

## Competitor comparison

The [competitor workflow](../../.github/workflows/benchmark-competitors.yml)
validates each native port and both Crank Wasm builds against the Python
oracle before measuring. It checks every output byte and exit status on
standard input, including malformed records, ties, signed durations and
the 64 KiB boundary. Native validation also checks a file name containing
a space, a missing file and excess arguments. Missing-file diagnostics
vary by platform, but require a `log_summary:` prefix and status 1.

Only the seeded stdin workloads of 500, 20,000 and 800,000 lines are timed.
Each native sample includes startup, input, computation, formatting and
exit. Compare the two Wasm guest times separately. Raw samples, build
commands, source digests and CLI results are in the workflow artifacts.
See the [CI guide](../../docs/guides/ci.md#competitor-benchmarks).

```sh
python3 -m unittest tests.test_log_summary
./crank test --backend all applications/log_summary/main.crk
./crank test --backend all applications/log_summary/checks.crk
```

[Parser measurements](parser-performance.md) cover native instruction counts, Wasm fuel and module sizes on the same input.

[Time-zone evidence](timezone-evidence.md) compares repeated local hours
with ordinary hours and explains why both yield the same service summary.
