# Measuring profile-guided builds

On Linux with Clang and its matching LLVM profiling runtime and
`llvm-profdata`, run either workload from the repository root.

```sh
python3 tools/bench/benchmark_pgo.py word-count --samples 10
python3 tools/bench/benchmark_pgo.py json --samples 10
```

The probe builds one release C translation unit with LTO disabled. It
compiles the same source with the same base flags for the control,
instrumented training binary and profile-guided binary. Only medium input
trains the profile. Both measured binaries must match the independent
oracle on every workload case, including invalid input, before timing.

The JSON report includes source identity, compiler flags, executable sizes,
elapsed nanoseconds and the median of paired large-input time ratios.
Each pair reverses the previous order. A ratio below one means the
profile-guided binary finished sooner. Measurements include process startup,
stdin transfer and output capture. Repeat on a quiet machine before drawing
conclusions. This diagnostic leaves compiler defaults and thresholds intact.
