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
