# Opt-in compiler phase profiles

For one CLI invocation, set `UNI_COMPILER_PROFILE` to a new JSON path:

```sh
UNI_COMPILER_PROFILE=outputs/profile/build.json python3 uni.py build examples/config-arena-report.uni --target native --native-artifact exe -o outputs/profile/native
```

The recorder is disabled by default, including clock reads. Importing `uni` does
not install it. The outer CLI consumes the environment setting before spawning
children, so child compiler processes cannot overwrite the report. An existing
report is refused. The destination starts as a `running` record; successful
finalization atomically replaces it. A killed process leaves incomplete evidence.
The final status is `complete` for exit zero, `failed` for a normal nonzero exit,
or `error` for an unhandled exception. Never accept a running/failed/error record
as a successful compilation.

Each event has an ID, parent ID, phase, exception flag, inclusive nanoseconds and
exclusive nanoseconds. Exclusive time subtracts direct child scopes in the same
recorder. Diagnostic-return failures may have no phase exception; consult the
CLI exit code and status. Events are recorded on scope exit, so their list order
is not start order. IDs preserve scope-entry order. Separate compiler clients
may use separate `CompilerProfiler` context managers; do not share one recorder
between threads or reuse a finalized recorder. Library API context completion
indicates the Python operation returned, not that a returned diagnostic list is
empty: that remains the caller's check.

| Phase | Boundary |
| --- | --- |
| compiler invocation | Whole CLI command; `run`/`test` also include guest execution, so use `build` for compilation measurements. |
| resolution | File loading, recursive module resolution and rewriting; includes nested parse scopes. |
| parse | Lexing/parsing, or parse-cache lookup and snapshot copying when a cache is supplied. |
| checking | Initial source type checking. |
| lower | Typed IR construction and all nested analyses. |
| specialization / specialization checking | Concrete instantiation work and rechecking. |
| ownership / liveness / origins / arena provenance | Individual existing semantic analyses. |
| drop insertion / cleanup verification / IR verification | Existing cleanup scheduling and verification passes. |
| emission / Direct Wasm emission | Generated C or Direct Wasm emission through the build APIs. |
| native objects | Dependency/tool identity, cache validation, object compilation and receipt work. |
| native dependencies / native tool identity | Subsets of native object preparation. The tool identity probe runs concurrently with the include scan, so its phase records only the remaining wait after the scan. |
| native compilation | One wall-clock scope per native build, from the first compiler launch until every launched compile has finished; absent when every object is reused. Compiles may run concurrently (`UNI_NATIVE_JOBS`), so it is not a sum of per-object compiler time, and it includes cache validation of units scheduled while earlier compiles run. |
| link | A native linker subprocess. |
| Clang Wasm compile/link | The combined Clang Wasm command; not a separate linker-only measurement. |

Counters `native_objects_compiled` and `native_objects_reused` count successful
object compilations and validated cache hits. Absent counters mean zero. Profile
records do not replace build receipts, source/tool hashes or correctness oracles.
There is no semantic cache reuse in this change, and no claimed speedup. Profile
under an appropriate controlled workload before selecting a scalability change.
