# Portability evidence

This page states what the standalone-runtime check proves and what it does not.
It is evidence for an explicit fixture corpus, not a claim of general
portability.

## What runs

`scripts/check_wasmtime.py` builds each fixture with both Wasm backends (direct
and Clang, the latter with `--release`), instantiates the module in Wasmtime
through its Python bindings and checks exact exit status and bytes written.
Nothing is timed.

```sh
outputs/portability-tools/bin/python scripts/check_wasmtime.py   # writes outputs/wasmtime-check-v3
```

The local tool directory holds Wasmtime 51.0.0 (`wasmtime` Python package). The
script installs nothing and changes no system configuration; the report records
the runtime version actually used.

## Corpus

Growable (no linear-memory ceiling; three rounds of every call on one instance):
`storage-collections`, `owning-rows` (nested owners), `record-destructure`
(atomic destructuring), `scoped-alias`, `text-validate`, `map-words`,
`config-report` (linear duplicate scan) and `config-hashed-report` (hashed
duplicate index). Both config programs run the valid sample and the malformed
sample, so a language-level error status (`1`, `error duplicate-key bytes 41 45`)
is checked on the same instance that later returns success.

Bounded (built with `--wasm-memory-pages`, never mixed with the growable group):
- `bounded-memory` with a two-page ceiling: `__run`, `arena_probe` (7) and `live` (0).
- `config-hashed-report` with a six-page ceiling (`bounded-oom`): a valid input,
  an input too large for the budget (`allocation failed`, status 1), the valid
  input again, the malformed input and the valid input once more, all on one
  instance and repeated three times. This exercises a language-level out-of-memory
  error followed by ordinary use of the same instance.

Trap parity (`trap` group): a small program built from source embedded in the
script (its hash is recorded) indexes a three-element array. A fresh instance per
call checks the in-bounds value, an unrelated export, and that an out-of-bounds
index traps with Wasmtime's `UNREACHABLE` trap code on both backends. No call is
made on an instance after a trap, and no recovery, cleanup or unwinding is
promised: a trap abandons the instance's state.

The expected outputs are written into the script and were taken from the
reference interpreter when the corpus was assembled.

## Pins recorded in `report.json`

Format `unified.wasmtime-check.v3`: compiler commit and the dirty tracked-source
list (compared again after the run), SHA-256 of every compiler source, runtime
header, library module, fixture, the script and this page, the exact build
command and module hash per variant, the Wasmtime version and the path of the
imported `wasmtime` module, Python and host versions, and a post-run recheck that
neither the sources nor the repository state changed.

Each call records its status, an output hash, the input size and hash, and the
bytes the guest consumed. Every call that is not an expected out-of-memory
result must consume exactly its whole input. For the expected out-of-memory
result the consumed count is recorded and `failed_phase` is `read` only when the
guest stopped before the end of the input; a fully consumed input does not show
which phase ran out of memory, so the field then says `unknown`. The
out-of-memory input (size and hash) is recorded once at the top of the report.

Each variant records the module's memory limits, decoded from its binary without
running it. Growable modules must declare no maximum; bounded modules must declare
an initial size equal to the requested maximum (two or six pages).

A run refuses an output directory that already holds a report, so earlier
evidence is never overwritten (the default directory is `outputs/wasmtime-check-v3`;
the earlier `outputs/wasmtime-check` snapshot is kept as is). Evidence from a run
is valid only for the commit and hashes it names.

## Not covered

- Full floating-point host formatting: the check host implements only the
  `env.read`, `env.write`, `env.write_bytes` and `env.integer` imports. A module
  that imports anything else is rejected rather than approximated.
- WASI: no WASI imports are provided or checked.
- Recovery after a trap, and any unwinding behavior.
- Exports with aggregate signatures and cross-instance owner transfer.
- Real ARM64 hardware. Emulated ARM64 smoke runs are not hardware evidence;
  hardware and ARM sanitizer validation are deferred to the published GitHub
  Actions workflow. This script runs on the host it is invoked on and says so
  in the report (`machine`).
- Performance, memory-use or timing claims of any kind.
