# Native byte-slice equality benchmark

The compiler lowers native equality between two `[]u8` slices to `memcmp`
after checking that the lengths match and are nonzero. The benchmark compares
the compiled configuration parser before and after that change. Both versions
retain duplicate detection. The handwritten C parser builds from the baseline
archive and serves as a same-session control.

Run from the repository root with Git, Clang, Node and Python:

```sh
candidate=1f80d0389f9750af8b5af14879afbd89f2339629
output=outputs/native-byte-equality/local
python3 tools/bench/benchmark_native_byte_equality.py verify --candidate "$candidate" --output-dir "$output"
python3 tools/bench/benchmark_native_byte_equality.py measure --candidate "$candidate" --output-dir "$output" --samples 9
```

`verify` creates both source snapshots from Git commits under an empty output
directory. It checks the baseline generated C against the archived native
profile. Each build and phase variant checks stdout and exit status on the 220
unique oracle inputs, including malformed inputs and duplicates. The Direct and
Clang Wasm controls run the large input and check complete input consumption.
Direct Wasm must match byte for byte, and Clang Wasm must match across standard
sections. Custom sections can contain per-build debug paths.

`measure` reuses the verified artifacts and rechecks the archives, extracted
sources, harness, workload, compiler and artifacts before and after the
measurement. Each round shuffles six fresh-process jobs for the Unified
baseline, Unified candidate and fixed C control. All jobs use the same unique
2,048-entry workload of 194,973 bytes and check against the same oracle.
The uninstrumented executables supply process-wall measurements. The separate
phase executables report elapsed monotonic time for the five parser scopes.
The instrumentation includes callees, adds clock overhead and can affect
optimization. The phase scopes omit some work, including report construction.

The generated report shows medians and observed ranges, with paired
baseline-minus-candidate differences and baseline-to-candidate ratios for
process wall and duplicate search. These are local results for one workload.
`raw.json` includes each observation, the execution order, exact build
commands, input and artifact hashes, and tool versions. `verification.json`
contains the untimed checks and the pins required by measurement.

See the [completed paired results and correctness gate](RESULTS.md). Use the same
Python executable for verification and measurement; tool paths are pinned.
