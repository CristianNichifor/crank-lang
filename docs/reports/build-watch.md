# Save latency for hosted native watch

Run the paired benchmark on Linux with the checkout's Python and Clang toolchain.

```sh
python3 tools/bench/benchmark_build_watch.py --samples 3 --lines 150 --modules 3 --json outputs/build-watch.json
```

The benchmark uses two resident watch instances. The fresh arm checks and
lowers the whole program on every save. The incremental arm keeps the module
store. Both use hosted scalar debug builds, with one native object compiler job
and a private object and link cache per arm. Each arm gets an untimed seed
build. Every timed save gives the same leaf worker's return a new integer
offset, so no previously built object can satisfy that changed unit. The arms
take turns going first. Each watch round receives the edited file directly,
which excludes polling, debounce and process startup.

The clock starts before the source write. Save-to-C ends when the C bundle
reaches native artifacts generation, before object compilation and linking.
Save-to-published ends at the watch publication callback. Save-to-running ends
when the newly installed executable produces its output and exits. This last
measurement includes launching the native executable and running the benchmark
program. The JSON includes every sample and the object reuse counts. Console
output summarizes the median and range for each milestone.

Every build pair must agree on diagnostics, the complete in-memory C bundle,
the published C, header, manifest and layouts, and the executable's output and
exit status. An independent expected output is calculated from the workload
and edit offset. An incremental fallback or mismatched answer fails the run.
The timing excludes parity reads and comparisons. The typed IR sidecar
contains compiler counters and internal identifiers, and has its own parity
contract.

## Editor comparison on the same runner

The [watch and editor workflow](../../.github/workflows/watch-editor-evidence.yml)
runs five paired saves on a generated workload and then five rounds per
project on copies of formatter, build_tool and KV. It runs when its drivers
change or on manual dispatch. The artifact includes the host, commit, raw
watch samples and editor results. Timing has no pass threshold.

For each project the editor moves an imported declaration, introduces a
syntax error and repairs the file. It closes the buffer after one more
invalid edit to test restoration from disk. Diagnostics, definitions and
references must match fresh analysis at each step. Timing starts at the
full-text change and ends at the edited file's diagnostic notification.
It excludes the separate navigation checks. With five samples the reported
nearest-rank p95 is the slowest sample in that category.

```sh
python3 tools/bench/benchmark_lsp.py --projects --samples 5 --output outputs/editor.json
```

## Initial hosted comparison

The [x64 run](https://github.com/CristianNichifor/crank-lang/actions/runs/52121830317)
on the PR merge tree `b9e9f1736` used Python 3.14.0 and Clang 18.1.3.
All six native build pairs agreed on the 143-line, three-worker workload.
These are milliseconds across five timed saves on a shared runner.

| Milestone | Fresh median (range) | Incremental median (range) |
| --- | ---: | ---: |
| Generated C | 17.00 (16.88–17.01) | 14.30 (14.21–14.66) |
| Published | 100.02 (97.72–102.50) | 96.33 (95.98–97.87) |
| Executed | 100.61 (98.31–103.03) | 96.91 (96.52–98.46) |

Editor answers matched fresh analysis throughout. The first valid edit
accounted for the slowest sample in all three projects. Later valid edits
fell between 20.9 and 51.1 ms across the projects.

| Project | Valid median / p95 ms | Invalid median / p95 ms | Repair median / p95 ms |
| --- | ---: | ---: | ---: |
| Formatter | 21.3 / 1572.3 | 11.2 / 12.5 | 20.7 / 21.4 |
| Build tool | 51.0 / 1244.6 | 6.9 / 7.4 | 51.2 / 51.7 |
| KV | 25.8 / 627.5 | 5.4 / 5.7 | 25.9 / 26.1 |
