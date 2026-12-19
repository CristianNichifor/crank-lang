# Crank

Crank is an experimental programming language with explicit ownership, inferred
borrowing, deterministic cleanup, and native and WebAssembly compilation.

**Status: an actively developed MVP, not a stable language release.** Syntax,
APIs, artifact formats, and supported targets may change. The compiler is a
Python bootstrap implementation; it is not self-hosted.
Development snapshots are identified by their Git commit; specification milestone
labels are not product versions. See the [versioning policy](docs/guides/versioning.md).

The command is `crank` (`./crank` from the repository root) and sources end in
`.crk`. Some historical documents still use the earlier name **Unified**.

## What works

- Four execution paths: interpreter, native C/Clang, Direct Wasm, and Clang Wasm.
- Modules, generic types and functions, tagged enums, explicit ownership,
  deterministic last-use cleanup, scoped mutable aliases, borrowed lookup results,
  and read-only views over owning collections.
- Text, List, Map, Set and generational Pool libraries; hosted and fixed-region
  arenas, checked allocation-domain lifetimes, and native allocator providers.
- Native C imports for supported scalars and borrowed byte slices, lexical
  `unsafe` call sites, and content-pinned foreign objects/static archives.
- Persistent compiler sessions with checked function reuse, immutable snapshots,
  eligible emitted-C body reuse, and native object reuse. This is selective reuse,
  not a fully incremental frontend: source checking and global analyses still
  run. Inspectable compilation and artifact-only emission have distinct costs;
  neither currently provides sub-second large builds.
- Informational function-effect reports, a bounded multi-module dependency-graph
  application, and a bounded ASCII lexer/parser written in Crank as initial
  self-hosting steps.

## Validation and current limits

GitHub Actions runs correctness checks on Linux x64 and ARM64, including unit
and conformance shards, native sanitizers, Direct/Clang Wasm differential checks,
and standalone Wasmtime checks. Both architectures passed for the merged
[session-lifetime and aggregate-parity change](https://github.com/CristianNichifor/crank-lang/pull/40).
See [CI](docs/guides/ci.md) for the matrix and recorded toolchain versions; a passing
commit does not establish support for every platform or runtime.

Benchmarks cover parsing, borrowing and compiler iteration workloads. Reports
separate process startup from guest execution where applicable and identify
workloads, source revisions, toolchains and measurement limits. Warm compiler
reuse is useful, but cold session compilation and cache memory remain active
performance work. Results are workload-specific, not a claim of universal
performance or complete memory safety.

The Python compiler remains authoritative. The self-hosting experiments are
bounded subsets, not a replacement compiler. General raw-pointer/callback C
interop, automatic header ingestion, concurrency, explicit SIMD, and broader
hardware/freestanding support remain roadmap work. Runtime traps do not unwind
owners or defers; recoverable error propagation does run cleanup.

## Try it

From the repository root, with Python installed:

```sh
./crank run examples/telemetry.crk
```

Native compilation requires Clang; Clang Wasm also requires `wasm-ld`, and the
included Wasm runners use Node:

```sh
./crank build examples/telemetry.crk --target native -o outputs/telemetry
./outputs/telemetry/program
./crank verify
```

Use [`--native-simd`](docs/reference/simd-int.md) with `--target native`
to select integer and [floating-point](docs/reference/simd-float.md) vector
arithmetic and comparisons on x86-64 or AArch64.
For example, build the integer checksum workload with

```sh
./crank build benchmarks/simd-int/main.crk --target native --native-simd -o outputs/simd-int
```

For compute-only programs with parallel task groups, the experimental
[`crank run-wasm-workers`](docs/reference/wasm-workers.md) command runs
Clang Wasm with a single Node worker.

For a streaming byte transform, [`crank run-wasi-filter`](docs/guides/wasi-held-streams.md)
builds and runs a WASI 0.2 filter with explicit stdin and stdout grants.
Both Wasm backends support this command with the optional Wasmtime Python bindings.

Bound live heap bytes on any backend with `--memory-limit`; an allocation past
it fails with `mem.Error.OutOfMemory`, and on Wasm it also sizes linear memory
(see [SPEC.md](SPEC.md#memory-limit)):

```sh
./crank run examples/telemetry.crk --backend native --memory-limit 64MiB
```

See the [quickstart](docs/guides/mvp-quickstart.md) and
[compiler guide](docs/guides/compiler-guide.md) for toolchain details and more examples.

For TCP programs, use [`./crank-stream`](tools/connected_stream/README.md)
on POSIX or `python crank-stream` on Windows. The host can connect once to
an explicitly granted numeric endpoint or use a connection or listener
passed by POSIX descriptor or Windows socket sharing. Crank programs
read and write through `core:io` on all four backends. Run
`./crank-stream --help` for options.

## Repository map

| Path | Contents |
| --- | --- |
| `crank`, `crank.py` | The command line; run `./crank` |
| `crank_lang/` | The compiler: `frontend`, `semantics`, `ir`, `backends` (`c`, `direct_wasm`, `shared`), `incremental`, `interpreter`, `tooling` |
| `base/`, `core/` | The library: `base:` is freestanding, `core:` needs a host |
| `runtime/` | What compiled programs run on: C headers in `c`, JavaScript hosts in `js` |
| `examples/`, `applications/`, `selfhost/` | Programs written in Crank |
| `tests/` | Unit tests (`test_*.py`) and the program corpus (`pass`, `reject`, `trap`, `exit`) |
| `tools/` | Developer programs: `bench`, `profiling` and `checks` (conformance, fuzzing) |
| `benchmarks/` | Benchmark programs, ports to other languages and archived results |
| `scripts/` | CI and release scripts |
| `docs/` | Everything else in writing; start at the [index](docs/README.md) |

## Documentation

- [Index of all documents](docs/README.md)
- [Language specification](SPEC.md)
- [Implementation roadmap and evidence](docs/history/foundation-execution.md)
- [Ownership and cleanup contract](docs/reference/operational-contract.md)
- [Native C imports and borrowed byte slices](docs/reference/c-interop.md)
- [Native allocator providers](docs/reference/native-provider-runtime.md)
- [Generational pools](docs/reference/pool.md)
- [Emitted-C reuse and its limits](docs/internals/emitted-c-reuse.md)
- [Function effect reports](docs/reference/function-effects.md)
- [HTTP client and server](applications/http_pair/README.md) with an explicitly granted loopback connection
- [JSON service](applications/json_service/README.md) with session-local resources
- [File pipeline](applications/file_pipeline/README.md) with scoped parallel scans
- [Mini Lang](applications/mini_lang/README.md), a bounded postfix interpreter
- [Orbit atlas](applications/wasm_lab/README.md), an offline Julia set explorer with two Wasm backends
- [Graph analyzer application](applications/graph_analyzer/README.md)
- [Log summary application](applications/log_summary/README.md)
- [Link check application](applications/link_check/README.md), native and as a WASI module with one folder
- [File search application](applications/search/README.md), native and as a WASI module with one folder
- [Key-value store application](applications/kv/README.md), a store in one file that survives a crash
- [Self-hosted lexer slice](docs/internals/selfhost-lexer.md)
- [Bounded self-hosted parser](docs/internals/selfhost-parser.md)
- [Contributing](CONTRIBUTING.md)
- [Borrowing benchmark and limitations](docs/reports/borrowing-benchmark.md)

## License

Copyright (c) 2026 Cristian Nichifor / CN Webify.

Crank's original code and documentation are available under
**[Apache-2.0](LICENSE-APACHE) OR [MIT](LICENSE-MIT)**, at your choice.
You do not need to comply with both licenses. See [LICENSE](LICENSE).
Third-party components retain their own licenses.
