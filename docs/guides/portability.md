# Portability evidence

This page states what the standalone-runtime check proves and what it does not.
It is evidence for an explicit fixture corpus, not a claim of general
portability.

## What runs

`scripts/check_wasmtime.py` builds each fixture with both Wasm backends (direct
and Clang, the hosted groups with `--release`), instantiates the module in Wasmtime
through its Python bindings and checks exact exit status and bytes written.
Nothing is timed.

```sh
outputs/portability-tools/bin/python scripts/check_wasmtime.py   # writes outputs/wasmtime-check-v4
```

The local tool directory holds Wasmtime 51.0.0 (`wasmtime` Python package). The
script installs nothing and changes no system configuration; the report records
the runtime version actually used.

## Corpus

Growable (no linear-memory ceiling; three rounds of every call on one instance):
`storage-collections`, `owning-rows` (nested owners), `record-destructure`
(atomic destructuring), `scoped-alias`, `text-validate`, `map-words`,
`benchmarks/config/config-report` (linear duplicate scan) and
`benchmarks/config-hashed/config-hashed-report` (hashed duplicate index). Both config programs run the valid sample and the malformed
sample, so a language-level error status (`1`, `error duplicate-key bytes 41 45`)
is checked on the same instance that later returns success.

Bounded (built with `--wasm-memory-pages`, never mixed with the growable group):
- `bounded-memory` with a two-page ceiling: `__run`, `arena_probe` (7) and `live` (0).
- `benchmarks/config-hashed/config-hashed-report` with a six-page ceiling (`bounded-oom`): a valid input,
  an input too large for the budget (`allocation failed`, status 1), the valid
  input again, the malformed input and the valid input once more, all on one
  instance and repeated three times. This exercises a language-level out-of-memory
  error followed by ordinary use of the same instance.

Foundations (`foundation` group): fixed-region backing/cleanup (47) and typed
key-policy collision/transfer (38), and explicit System/Hosted/Fixed allocator
authority (43), each checking exact CLI bytes and its scalar
`probe` export, three rounds on one instance.

Read-only access (`readonly` group): `readonly-views`, `borrowed-lookup` and
`owning-slices` check their exact CLI output and internal zero-live-allocation
assertions, three calls on each instance. This covers returned slices from
shared owner parameters, shared borrowed lookup values/keys (including an empty
value), and nonowning descriptors over owning elements.

The same group also builds an embedded input-driven fixture with a three-page
ceiling. It reads owned binary input, exposes it through an owning-element slice,
forwards a borrowed element result, and reads a helper-returned byte view. Each
round checks empty input, 768 bytes including NUL and invalid UTF-8 bytes, an
oversized input returning `allocation failed`, ordinary binary input again and
an explicit `live` export returning zero. All five calls repeat three times on
one instance. Successful calls must consume every input byte; the expected OOM
records its actual consumed count and does not infer a parser phase. Both
backends must declare exactly three initial/maximum pages. Selecting only
`--group readonly` produces eight variants and 48 checked calls. It adds no
public aggregate export or cross-instance ownership contract.

Fixed-only nested allocation (`fixed-region` group): an embedded source fixture
combines Map rehash, List(Buffer(u8)), Set, Text and ByteBuilder through explicit
allocator authority. Both emitters use `--profile freestanding` without a caller
memory ceiling. This nested fixture uses Clang without `--release` to bound
compile cost; it makes no optimized-code claim. The binary must have zero imports,
no `memory.grow`, and equal
initial/maximum memory. `probe` returns 42 and `live` returns 0, repeated three
times on one instance. This checks the bounded region allocator; it does not
claim that the module performs no allocations.

Groups can be selected with repeated `--group` options, for example
`--group foundation --group fixed-region`; the report names the selected groups.

Trap parity (`trap` group): a small program built from source embedded in the
script (its hash is recorded) indexes a three-element array. A fresh instance per
call checks the in-bounds value, an unrelated export, and that an out-of-bounds
index traps with Wasmtime's `UNREACHABLE` trap code on both backends. No call is
made on an instance after a trap, and no recovery, cleanup or unwinding is
promised: a trap abandons the instance's state.

Files under WASI (`wasi-files` group): `tests/fixtures/wasi-files.crk` is built
with `--wasi` and run once for each of 32 requests, each time on a fresh tree of
which the module is given one directory. It reads, lists, creates, extends and replaces
files there, renames and deletes them, and reaches nothing outside through `..`, an absolute path or a
symbolic link. Under `node:wasi`, which runs these modules without Wasmtime, this is
not a sandbox if another program can change the directory.

Showcase (`showcase` group): [`applications/link_check`](../../applications/link_check/README.md),
[`applications/search`](../../applications/search/README.md) and [`applications/kv`](../../applications/kv/README.md)
are built with `--wasi` and run twice each, the search with the argument `pump` and the store with `plants.kv list`. Round 0 gives the program its
sample folder and checks the output against `sample.txt`; round 1 gives it no folder
and checks status 2 and the message.

The other expected outputs are written into the script and were taken from the
reference interpreter when the corpus was assembled.

## Pins recorded in `report.json`

Format `unified.wasmtime-check.v4`: compiler commit and the dirty tracked-source
list (compared again after the run), SHA-256 of every compiler source, runtime
header, library module, fixture, the script, its focused runner test and this page, the exact build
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
an initial size equal to the requested maximum (two, three or six pages). The fixed-region
group also records binary resource proof with equal implicit memory limits.

A run refuses an output directory that already holds a report, so earlier
evidence is never overwritten (the default directory is `outputs/wasmtime-check-v4`;
the earlier `outputs/wasmtime-check` snapshot is kept as is). Evidence from a run
is valid only for the commit and hashes it names.

## Not covered

- Full floating-point host formatting: the check host implements only the
  `env.read`, `env.write`, `env.write_bytes`, `env.write_error` and `env.integer`
  imports. A module that imports anything else is rejected rather than approximated.
- WASI calls other than files, program arguments and standard streams.
- Recovery after a trap, and any unwinding behavior.
- Exports with aggregate signatures and cross-instance owner transfer.
- Real ARM64 hardware. Emulated ARM64 smoke runs are not hardware evidence;
  hardware and ARM sanitizer validation are deferred to the published GitHub
  Actions workflow. This script runs on the host it is invoked on and says so
  in the report (`machine`).
- Performance, memory-use or timing claims of any kind.
