# Crank

Crank is an experimental systems language. You choose where storage comes
from, lend data without copying it and handle recoverable failures with typed
errors. The compiler checks loans and runs cleanup at last use. Native code
builds through Clang. WebAssembly builds directly or through Clang. A Python
interpreter runs the same checked program.

[Install](#install) · [First program](#first-program) · [Language tour](docs/guides/language-tour.md) · [Specification](SPEC.md) · [Documentation](docs/README.md) · [Roadmap](ROADMAP.md)

```crk test
trait Price { fn cents(self: ref Self) -> i32 }

type Ticket { amount: i32 }
impl Price for Ticket {
    fn cents(self: ref Self) -> i32 { return self.amount }
}

fn pair(item: ref dyn Price) -> i32 { return 2 * Price.cents(item) }

test "borrow a ticket for one call" {
    mut ticket = Ticket { amount: 125 }
    assert_equal(pair(dyn(Price, ref ticket)), 250)
    ticket.amount += 25
    assert_equal(pair(dyn(Price, ref ticket)), 300)
}
```

`pair` borrows a ticket through an interface, without allocating a wrapper. Save the block as
`ticket.crk` and run `./crank test ticket.crk --backend all` for all four backends.

## Install

The interpreter needs only Python. Native builds need Clang, Clang Wasm also `wasm-ld`, and
the Wasm runners Node. Run `./crank` in a checkout, or
[install a local toolchain](docs/guides/local-install.md) and put `crank` on your path.

## First program

```sh
crank new hello
cd hello
crank check
crank run
crank test --backend all
```

The program prints `42`. Run [`crank guide`](docs/guides/offline-guide.md) for a
short offline syntax reference. To explore a module, try
[`crank api core:pool --contracts-only`](docs/guides/module-api.md) for public
signatures and documentation.

Next steps

- [Take the language tour](docs/guides/language-tour.md): ten short steps from values to tasks.
- [Connect your editor](docs/guides/editor-projects.md) to check changes as you type.
- [Run a program on each target](docs/guides/running-programs.md): native, Wasm, WASI and network programs.
- [Add a dependency](docs/guides/local-dependencies.md) from a folder, a
  [Git commit](docs/guides/git-dependencies.md) or a [registry](docs/guides/local-registry.md).
  Builds never fetch one.

## Library

`base:` is freestanding and `core:` needs a host. The [index](docs/README.md#language-and-library-reference)
lists the pages by topic: language, storage, text and data, I/O and network, tasks, and tools.
[Choose a feature](docs/README.md#choose-a-feature) goes from a goal to the page and its limit.

[SIMD vectors](SPEC.md#explicit-simd) have fixed 128-bit and 256-bit shapes.
[Load and store complete blocks](docs/reference/simd-slice.md) at any
element offset and use [lane masks](docs/reference/simd-mask.md) to find
the first matching lane. Both widths use 16-byte alignment. Native Clang
builds can count equal bytes directly with `simd_mask.count(simd_mask.equal(a, b))`.
The [search application](benchmarks/simd-scan/README.md#integrated-search-results-on-582)
uses 32-byte blocks to count newlines and a scalar loop for the tail.
On the #582 streaming input, the complete command ran 1.395× as fast as
the scalar baseline on x64 and 1.540× on ARM64. Short and dense inputs
showed no clear gain. [512-bit vectors](docs/design/wider-simd.md#application-decision)
remain deferred.

## State

This is a development snapshot. The [versioning policy](docs/guides/versioning.md)
uses Git commits to identify builds. Syntax, APIs and artifact formats can
change. The Python compiler remains authoritative.
The [experimental Crank frontend](docs/internals/selfhost-inventory.md#bounded-semantic-comparisons)
now checks a subset of functions and loops, including fixed arrays passed by value.
In the [#591 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/53246212515),
it matched Python on 53 valid programs and 74 first diagnostics and
reported 20 cases as unsupported. The current comparison adds repeated
initializers, array copies, indexed arithmetic updates, whole-array
assignments and array signatures for 178 cases in total. The [self-hosting checklist](ROADMAP.md#before-self-hosting)
tracks the remaining work before bootstrapping.

- The [#290 qualification](docs/status/qualification-290.md) records the
  Linux, macOS and Windows checks and exclusions for that revision.
  See the [platform matrix](docs/status/capabilities.md) for individual
  workloads and the [readiness checks](docs/status/production-readiness.md)
  for how each feature is tested.
- On hosted Linux, [incremental builds](docs/guides/compiler-guide.md#build-on-every-save)
  can rebuild executables and shared libraries with linked C inputs and
  preserve explicit library names. Use `--watch --watch-compiler incremental`.
  [Eligible saves](docs/reports/build-watch.md#native-stage-profiles-for-shared-and-foreign-saves)
  can reuse an unchanged linked image.
- [Aliases for concrete generic records and enums](docs/reference/generic-data-contract.md#identity-and-validity)
  now work in nested explicit type arguments and `buffer.reserve`.
- Editors can [show syntax diagnostics while the project loads](docs/guides/editor-projects.md#show-syntax-diagnostics-while-the-project-loads).
  In the [#590 x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53243729033),
  median entry previews took 2.6–7.2 ms across three projects. Full opening
  medians ranged from 649 to 1,303 ms, above the 500 ms goal. All 18 candidate
  sessions met 200 ms for first navigation and 75 ms for undo.
- [Select workspace members](docs/reference/workspace.md) with repeated
  `--member` options. Inspect [local dependencies](docs/guides/local-dependencies.md)
  with `crank lock --graph` and verify pins with `crank lock --check`.
  Direct resolution remains the default. To follow local dependencies
  across packages, set `transitive = true` under `[resolution]` in the
  entry manifest.
  [Transitive local roots](docs/guides/local-dependencies.md#use-transitive-local-roots)
  are opt-in per project. The entry controls permissions and pins.
- [Native task measurements](docs/status/production-readiness.md#task-grain-and-http-progress)
  showed 2.70× speedup on x64 and 3.51× on ARM64 for four participants
  versus one on a compute-heavy workload. Tiny jobs still favored sequential
  execution. Native `--threads N` includes the caller. For uneven work,
  [compare bounded batches](benchmarks/task-jsonl/README.md) with one worker
  and include preparation and startup costs.
- The [experimental Windows server](docs/reference/server.md#windows-trial)
  uses native `WSAPoll` with `--experimental-windows-server`. The launcher
  caps the connection table at 512 slots. A [Windows loopback run](https://github.com/CristianNichifor/crank-lang/actions/runs/53048000560)
  filled and drained the table 16 times, verifying 16,384 replies across
  8,192 connections. Concurrent occupancy never exceeded 512.
- The [Linux HTTP trial](docs/status/production-readiness.md#task-grain-and-http-progress)
  held 100,000 loopback connections. At 1,024 paced readers it averaged
  20,478 verified replies/s across eight four-second windows.
  The [per-address admission index](docs/reference/server.md) remains experimental.
- The [roadmap](ROADMAP.md) and [Python compiler measurements](docs/reports/python-compiler-priorities.md)
  explain where compilation and editor time go and which experiments come next.

[CI](docs/guides/ci.md) describes the jobs and their toolchains. [Benchmark reports](docs/guides/bench-measurement.md)
compare specific workloads. Target support varies by feature, and a passing
workload does not establish general performance or safety.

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

To work on Crank itself, read [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Copyright (c) 2026 Cristian Nichifor / CN Webify.

Crank's original code and documentation are available under
**[Apache-2.0](LICENSE-APACHE) OR [MIT](LICENSE-MIT)**, at your choice.
You do not need to comply with both licenses. See [LICENSE](LICENSE).
Third-party components retain their own licenses.
