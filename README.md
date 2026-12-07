# Crank

Crank is an experimental programming language with explicit ownership, inferred
borrowing, deterministic cleanup, and native and WebAssembly compilation.

**Status: an actively developed MVP, not a stable language release.** Syntax,
APIs, artifact formats, and supported targets may change. The compiler is a
Python bootstrap implementation; it is not self-hosted.
Development snapshots are identified by their Git commit; specification milestone
labels are not product versions. See the [versioning policy](docs/VERSIONING.md).

The implementation and historical documentation currently use the name
**Unified**, the `uni.py` command, and `.uni` source files. The Crank project name
does not change those interfaces yet.

## What works

- An interpreter, native C/Clang backend, Direct Wasm backend, and Clang Wasm backend.
- Modules, generic records/enums/functions, owning collections, scoped mutable
  access, shared borrowed lookup results, and read-only views.
- Text, List, Map and Set libraries; hosted and fixed-region arenas with checked
  allocation-domain lifetimes.
- Native scalar C imports through explicit `extern "C"` declarations and lexical
  `unsafe` blocks, with trusted native object inputs.
- Conformance, sanitizer and differential tests, plus standalone Wasmtime checks.

Broader C interoperability (including pointers and callbacks), user-defined
allocator implementations, semantic incremental checking, and concurrency remain
roadmap work. Real ARM64 CI validation is not yet established. Benchmark results
describe particular workloads and machines,
not universal performance or memory-safety guarantees.

## Try it

From the repository root, with Python installed:

```sh
python3 uni.py run examples/telemetry.uni
```

Native compilation requires Clang; Clang Wasm also requires `wasm-ld`, and the
included Wasm runners use Node:

```sh
python3 uni.py build examples/telemetry.uni --target native -o outputs/telemetry
./outputs/telemetry/program
python3 uni.py verify
```

See the [quickstart](docs/MVP-QUICKSTART.md) and
[compiler guide](docs/COMPILER-GUIDE.md) for toolchain details and more examples.
The GitHub workflow records its pinned tool versions and validates x64/ARM64
runner identity; configuration alone is not evidence that those runs passed.

## Documentation

- [Language specification](SPEC.md)
- [Implementation roadmap and evidence](docs/FOUNDATION-EXECUTION.md)
- [Ownership and cleanup contract](docs/OPERATIONAL-CONTRACT.md)
- [Native scalar C imports](docs/C-INTEROP.md)
- [Contributing](CONTRIBUTING.md)
- [Borrowing benchmark and limitations](docs/BORROWING-BENCHMARK.md)

## License

Copyright (c) 2026 Cristian Nichifor / CN Webify.

Crank's original code and documentation are available under
**[Apache-2.0](LICENSE-APACHE) OR [MIT](LICENSE-MIT)**, at your choice.
You do not need to comply with both licenses. See [LICENSE](LICENSE).
Third-party components retain their own licenses.
