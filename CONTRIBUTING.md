# Contributing to Crank

Crank is an experimental programming-language implementation. Language syntax,
compiler interfaces and generated artifact formats may change. The specification
and operational contract describe implemented behavior; proposals are not promises.

## Development

Use Python 3.10 or newer for the compiler and interpreter. Native builds require
Clang; Clang Wasm builds also require wasm-ld. Node runs the included Wasm host.
Wasmtime checks use the separately pinned optional Python environment described
in docs/guides/portability.md. Cross-language benchmark ports have additional toolchain
requirements documented beside each benchmark.

From the repository root:

```sh
./crank run examples/telemetry.crk
python3 -m unittest discover -s tests -p 'test_*.py'
./crank verify
```

The full gate checks interpreter/native/Clang-Wasm/direct-Wasm agreement,
compile-time rejections, traps and native sanitizers. Run LeakSanitizer outside
ptrace/debugger sandboxes. Preserve `outputs/conformance/report.json` and the
command log when reporting failures. Some reference-port checks are opt-in;
follow the relevant benchmark README rather than treating a skipped port test
as a successful comparison.

For a compiler change, add a focused regression reproducing the behavior and a
conformance fixture when it affects execution, cleanup or diagnostics. Include
all affected backends and ordinary-error paths. Runtime traps do not unwind
owners or defers; do not write tests that assume recovery after a trap.

See [correctness CI](docs/guides/ci.md) for phase commands, evidence and rerun rules.

To find focused checks, list likely test classes without importing tests,
building the compiler or running a gate. With no paths the command uses
changes since the merge base with `origin/dev`, including local edits.

```sh
python3 -B scripts/preflight.py --suggest
python3 -B scripts/preflight.py --suggest crank_lang/backends/direct_wasm/wasm_temps.py
```

The second command includes `tests.test_wasm_join.HighHalfTests` because
it calls a function imported from `wasm_temps.py`. The scan looks for direct
uses and can miss indirect calls. When it cannot identify a class, it
lists the module. Inspect suggestions before running them since a test
can itself invoke builds or external tools. CI still runs the full suite.

Before pushing, run the pull-request gates of CI locally, all at once:

```sh
python3 scripts/preflight.py                # format, docs examples, units, corpus, Wasmtime, kernel K0, check cache
python3 scripts/preflight.py --cachegrind   # also the instruction-count gate (needs Valgrind)
python3 scripts/preflight.py --only units corpus --jobs 8
```

It aims for 14 busy processes (`--jobs`), writes one log per gate to
`outputs/preflight/` and lists every gate it did not run. ARM64 runs only in CI.

## Patches

Keep each commit focused and use Conventional Commit subjects. Describe the
observable behavior, relevant semantic contract and validation performed. Do not
claim test execution on a target you did not run. Avoid unrelated formatting or
benchmark changes in compiler patches.

New storage or borrowing features need explicit evaluation-order, move,
partial-initialization, failure-atomicity and cleanup rules. New allocator paths
must preserve originating-domain release and checked lifetime provenance.

## Performance results

Correctness preflight precedes measurement. Use a clean committed source tree,
record tool versions and source/input/artifact hashes, and coordinate a quiet
window. Keep native process time, Wasm guest time and whole-process RSS separate.
Preserve raw samples and limitations; historical runs are not paired controls.
Do not overwrite existing benchmark archives.

## Reporting a problem

Provide a minimal `.crk` source, exact command, compiler commit, operating system,
architecture and tool versions. Include expected and actual output or the full
diagnostic. For crashes, indicate whether the program trapped intentionally or
the compiler/host failed. Do not include private input data or credentials.
