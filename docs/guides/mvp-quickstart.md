# Experimental MVP snapshot

Crank is a work in progress. This package is a pinned source snapshot with
repeatable build commands, not a stable language release or a binary installer.
The compiler is the Python bootstrap implementation. No installation or global
configuration changes are needed.

## Build and run

Requirements: Python 3, Node with WebAssembly support, and Clang with
its `wasm32` target and `wasm-ld` available. The benchmark report records the
specific versions tested; other versions are not certified by this snapshot.
Native builds use the host C toolchain. The supported smoke path is Linux.

From the extracted directory:

```sh
python3 scripts/smoke_mvp.py
outputs/mvp-smoke/native/program < examples/config/sample.cfg
node runtime/js/wasm-call.mjs outputs/mvp-smoke/direct < examples/config/sample.cfg
```

The smoke script builds native release, direct Wasm and Clang Wasm, then checks
both successful input and exact error output/status. It writes artifact hashes
to `outputs/mvp-smoke/smoke.json`. It can also be invoked by its absolute path
from another working directory.

To edit and run the reference application without a build step:

```sh
./crank run examples/config-arena-report.crk < examples/config/sample.cfg
```

Expected output:

```text
entries 5 section-bytes 20 key-bytes 27 value-bytes 34 digest 59794
```

See [the exact format](../reports/config-format.md), [the language specification](../../SPEC.md)
and [the roadmap](../../ROADMAP.md). The parser owns decoded fields, detects
case-sensitive duplicate keys and reports original byte spans. Duplicate
search is quadratic; this application is a benchmark witness, not a claim of
production parser throughput.

## Recreate the package

In the Git checkout, after committing the desired source:

```sh
python3 scripts/package_mvp.py --revision HEAD --output-dir outputs/release
```

This produces a commit-named `.tar.gz`, SHA-256 file and JSON manifest. It
packages only the selected Git commit, not uncommitted changes or ignored build
outputs. No tag, upload, deployment or installation is performed. Verify and
extract using the actual filename printed by the command:

```sh
cd outputs/release
sha256sum -c unified-mvp-COMMIT.sha256
tar -xzf unified-mvp-COMMIT.tar.gz
```

The source archive is deterministic for the same commit and Git/Python/zlib
toolchain. Generated executable bytes can depend on toolchain versions and
source/debug paths; cross-machine binary reproducibility is not promised.

## Scope

This application exercises hosted I/O and allocation. It reads a configuration,
reports errors and produces the same output through three compiled paths.
The smoke check covers this application only. See the [compiler guide](compiler-guide.md)
for execution options and the [reference index](../README.md) for the language
and library features in your checkout.

For benchmark reproduction, use [the benchmark protocol](../../benchmarks/config/README.md).
A full development check is `./crank verify`; leak sanitizer execution
requires an environment where ptrace/sandbox restrictions do not block LSan.
