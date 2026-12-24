# Crank

Crank is an experimental systems language. You choose where storage comes
from, lend data without copying it and handle recoverable failures with typed
errors. The compiler checks loans and runs cleanup at last use. Native code
builds through Clang. WebAssembly builds directly or through Clang. A Python
interpreter runs the same checked program.

[Start a project](#start-a-project) · [Try it](#try-it) · [Language specification](SPEC.md) · [Examples](examples/) · [Applications](applications/) · [Documentation](docs/README.md)

## A borrowed interface

A caller can lend different record types to one function without allocating
a wrapper. The receiver stays with its owner.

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

Save this as `ticket.crk` and run `./crank test ticket.crk --backend all`.
[Borrowed dispatch](docs/reference/borrowed-dispatch.md) explains the
rules for shared and exclusive returns, generic records, and passing a
view to a supertrait parameter. [Ownership and cleanup](docs/reference/operational-contract.md)
covers moves and loans. A recoverable error runs cleanup. A trap terminates
execution without unwinding owners or defers.

## Start a project

After [installing a local toolchain](docs/guides/local-install.md), run these
commands in a writable directory with the launcher on your path.

```sh
crank new hello
cd hello
crank check
crank run
crank test --backend all
```

The program prints `42`. [Connect your editor](docs/guides/editor-projects.md)
to check changes as you type. Use [`crank init`](docs/reference/project-creation.md)
for an existing directory. Commands find [the nearest project entry](docs/reference/project-entry.md)
when you omit a filename. Explicit files still work. Try the
[shipping quote client](applications/package_client/README.md) to add a
[local dependency](docs/guides/local-dependencies.md), verify the lockfile
and rebuild offline. For a [Git collection](docs/guides/git-dependencies.md),
select a full commit ID explicitly. For a [local registry](docs/guides/local-registry.md),
choose a [version range](docs/guides/registry-versions.md) when adding the package.
Builds never fetch dependencies.
For multiple projects, [workspace commands](docs/reference/workspace.md) run each member with its own grants and lockfile.

## Which checkout has what?

This is a development snapshot. The [versioning policy](docs/guides/versioning.md)
uses Git commits to identify builds. Syntax, APIs and artifact formats can
change. The Python compiler remains authoritative.

The [#289 snapshot](https://github.com/CristianNichifor/crank-lang/pull/289)
(`db437c5e`) includes hosted networking, file metadata, two-stage Linux
pipelines, Unicode 16.0 and native and Wasm debuggers. The [#290 snapshot](docs/status/qualification-290.md) adds
[project editor tasks](docs/guides/bench.md) and checks the
[migration walkthrough](docs/guides/migration.md) from an installed toolchain.
See the [qualification matrix](docs/status/production-readiness.md#general-purpose-candidate)
for the scope of each check. Earlier snapshots are listed below.

| Snapshot | Available at that point |
| --- | --- |
| [#256](https://github.com/CristianNichifor/crank-lang/pull/256) (`a25ef89f`) | Shared trait parameters, structured tasks, guarded native file reads, integer and floating-point SIMD, WASI stream filters and a TCP host for standard streams |
| [#257](https://github.com/CristianNichifor/crank-lang/pull/257) · merged as `362892d2` | Exclusive trait parameters and scoped shared trait locals, typed integer and boolean channels, up to eight Wasm workers with shared atomics, additional native SIMD operations, Direct Wasm debugger locals, single-read deadlines and a preconnected `core:net` stream |
| [#258](https://github.com/CristianNichifor/crank-lang/pull/258) · merged as `038f953a` | Plain record arguments and results for Clang Wasm workers, exact TCP transfers with partial progress, replay of application fuzz cases and Direct Wasm debug locations for mutable scalars and shared flat records |
| [#259](https://github.com/CristianNichifor/crank-lang/pull/259) · merged as `af514bef` | Guarded groups of up to eight file reads, four-field record channels, guest TCP requests on POSIX, direct-child wait budgets, field-derived ordering and streaming JSON Lines |
| [#260](https://github.com/CristianNichifor/crank-lang/pull/260) · merged as `679d3855` | Record and enum bounds, concrete associated types, derived hashing and descriptions, scoped POSIX worker teams, ordered TCP batches and guarded file writes |
| [#261](https://github.com/CristianNichifor/crank-lang/pull/261) · merged as `5ce5d339` | Mixed file operations with `--parallel-io`, rolling TCP admission with `--peer-workers` |
| [#262](https://github.com/CristianNichifor/crank-lang/pull/262) · merged as `e23101f5` | Windows worker teams, hosted Wasm network grants, nested record arguments in borrowed methods, record-valued function calls and checked guard normalization |
| [#263](https://github.com/CristianNichifor/crank-lang/pull/263) · merged as `5f53196e` | Windows ARM64 worker tests, POSIX socket and pipe polling, preconnected WASI sockets, fixed-array and integer step validation |
| [#264](https://github.com/CristianNichifor/crank-lang/pull/264) · merged as `208c51d7` | Windows IOCP peer scheduling, WASI guest dial and accept, slice element and range proof validation |
| [#265](https://github.com/CristianNichifor/crank-lang/pull/265) · merged as `54d657bc` | Experimental Direct Wasm compute workers, generic derivation, native platform fixes and concurrent I/O improvements |
| [#266](https://github.com/CristianNichifor/crank-lang/pull/266) · merged as `46813bf7` | Clang Wasm parallel file reads, deadline-aware TCP transfers, mixed native scheduling, Windows native directory support and an opt-in SIMD cost model |
| [#267](https://github.com/CristianNichifor/crank-lang/pull/267) · merged as `04df6091` | Granted I/O groups on both Wasm worker backends, native full-duplex groups, and default SIMD on supported hosted targets |
| [#268](https://github.com/CristianNichifor/crank-lang/pull/268) · merged as `46284ba7` | Split TCP cancellation, Windows worker reads, WASI setup ordering, borrowed slice results, Direct Wasm inline frames and native four-lane float extrema |
| [#269](https://github.com/CristianNichifor/crank-lang/pull/269) · merged as `7b34193a` | Scoped team reuse, worker effect checks, preconnected worker TCP, WASI request batches, checked documentation and IR verification |
| [#270](https://github.com/CristianNichifor/crank-lang/pull/270) · merged as `eb15e0b5` | Ordered team results, editor effect reports and resumable exact transfers on independently granted Linux and Windows sockets |
| [#271](https://github.com/CristianNichifor/crank-lang/pull/271) | Checked item documentation across tools, explicit ownership replay and Windows batch deadline handling |

See the [production readiness matrix](docs/status/production-readiness.md)
for backend coverage, opt-in features and remaining limits. All 35 checks
passed on each of #263 and #264. Nightly changes have separate tests.

## Choose a feature

| Goal | Start here | Boundary |
| --- | --- | --- |
| Understand a diagnostic | [`./crank --explain E172`](docs/reference/diagnostic-explanations.md) | Add `--json` for editor integration. Some codes have several meanings. |
| Find a retained bounds check | `./crank --explain-checks FILE --json` | Reports native element accesses. The [source-shape inventory](tools/checks/rule_inventory/README.md) compares equivalent programs across spellings. |
| Exchange HTTP messages | [HTTP client and server](applications/http_pair/README.md) · [Split reads](docs/guides/http-exchange.md) | The loopback pair uses fixed lengths. [Chunked decoding](docs/reference/http-chunked.md) requires explicit chunk and body limits. |
| Check output and measure a program | [Snapshots](docs/guides/snapshots.md) · [Benchmarks](docs/guides/bench.md) | Snapshot updates are explicit. Benchmarks time repeated process executions after one native release build. |
| Write structured events | [JSON Lines logs](docs/reference/log.md) · [Calendar](docs/reference/calendar.md) | Supply the output buffer and choose a sink. Calendar conversion supports UTC and fixed offsets. |
| Reproduce a failed property | [Deterministic replay](docs/reference/property.md) | Keep the seed and trial index to run one case again. |
| Queue work with fixed storage | [Deque](docs/reference/deque.md) · [Priority queue](docs/reference/priority-queue.md) | The deque stores copyable values. The priority queue accepts owners and pops the smallest item first. |
| Track membership by index | [Bitset](docs/reference/bitset.md) | Choose an exclusive upper bound at creation. Iterate in ascending order. |
| Decode a byte stream | [CSV counts](applications/csv_counts/README.md) · [Binary integers](docs/reference/binary.md) | CSV fields can span chunks. Binary reads and writes take byte offsets and check space before access. |
| Divide a runtime-sized range | [Bounded worker batches](docs/reference/work.md) | Each worker claims chunks until the range ends or the caller cancels. Join the tasks before using their results. |
| Share data between tasks | [Typed channel](docs/reference/sync.md) · [Task example](tests/pass/sync-channel-typed.crk) | One to eight senders and one receiver exchange scalars, four-field records or fixed-width blocks. Capacity is fixed. |
| Run I/O inside loops and helper functions | [Concurrent I/O](docs/design/threads-and-task-io.md#user-defined-io-tasks) | Native network tasks can suspend inside a helper. Both Node Wasm emitters support dedicated lanes for these tasks. |
| Mix reads, writes and syncs on independent files | [Parallel file I/O](docs/design/threads-and-task-io.md#parallel-file-io) | Use `--parallel-io --threads 2` for groups of 2 to 32 on hosted native Linux, macOS or Windows. Check file stability, exclusive output access and independent storage budgets first. |
| Read two to eight files concurrently | [Guarded reads](docs/design/threads-and-task-io.md#t3a-guarded-read-pairs) | Opt in with `--parallel-file-reads --threads 2` on hosted Linux, macOS or Windows with stable files. |
| Write to independent files | [Guarded writes](docs/design/threads-and-task-io.md#guarded-writes) | Use `--parallel-file-writes --threads 2` for eligible literal writes only when storage and failure budgets are independent. |
| Submit native jobs from C | [Scoped team example](tools/checks/native_team/README.md) | C11 hosts on POSIX and Windows can submit, cancel and join bounded batches of scalar calls to a pure Crank export. |
| Limit a wait for input | [File read deadlines](docs/design/threads-and-task-io.md#file-read-deadlines) | Use `--file-read-deadlines` alone for eligible single reads or combine it with `--parallel-file-reads --threads 2` for a checked group. A syscall can outlast the deadline. |
| Compare and hash records | [Generic bounds](docs/reference/generic-data-contract.md) · [Derived hashing](docs/reference/derived-hash.md) | Field-derived ordering and hashing require equality and matching field implementations. |
| Print a record or enum | [Derived descriptions](docs/reference/derived-describe.md) | Each field needs a compatible description. The caller supplies writer scratch space. |
| Locate a configuration error | [Error context](docs/reference/error-context.md) · [Validator](examples/config-location.crk) | Lines and byte columns start at one. The absolute byte offset starts at zero. |
| Validate UTF-8 across chunks | [Streaming validator](docs/reference/utf8.md#validate-a-stream-and-count-scalar-values) · [Count example](examples/utf8-count.crk) | A split sequence can continue in the next chunk. Finish the stream to detect incomplete input. |
| Work with C | [Imports, headers and callbacks](docs/reference/c-interop.md) · [Calling Crank](docs/guides/calling-crank.md) | Foreign code is trusted. Pointer operations and C calls require lexical `unsafe`. |
| Build a kernel | [Freestanding profiles](docs/reference/freestanding.md) | Native relocatable objects or host-independent Wasm, subject to the profile checks. |
| Control allocation | [Arenas](docs/reference/arenas.md) · [Native providers](docs/reference/native-provider-runtime.md) | The allocator is explicit. Each owner must fit within its storage lifetime. |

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

Hosted native builds on x86-64 and AArch64 lower supported [integer and
floating-point operations](docs/reference/simd-int.md#native-integer-simd)
to Clang vectors by default. Hosted core builds with `--target wasm
--wasm-backend direct` use SIMD128 when a supported operation is emitted.
Use `--scalar` for portable lane lowering.

```sh
./crank build benchmarks/simd-int/main.crk --target native -o outputs/simd-int
```

For programs with parallel task groups, the experimental
[`crank run-wasm-workers`](docs/reference/wasm-workers.md) command runs
with one to eight Node workers. It defaults to Clang Wasm. Select Direct
Wasm with `--wasm-backend direct`. Try a shared atomic counter
and a single-winner claim. The JSON result should show `"result":0` and
`"submissions":8`. Since #267, both backends accept explicit
file and directory grants on Linux and macOS. Their eligible groups can
run file reads, writes, syncs and metadata queries. Stream grants have
separate host and deadline requirements.

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_atomic.crk --workers 3
```

For a streaming byte transform, [`crank run-wasi-filter`](docs/guides/wasi-held-streams.md)
builds and runs a WASI 0.2 filter. Grant stdin and stdout explicitly or use
`--preopen-files IN_DIR INPUT OUT_DIR OUTPUT` with trusted directories,
a regular input file and a new output name. The transform receives only bytes.
Both Wasm backends support this command with the optional Wasmtime Python bindings.

Bound live heap bytes on any backend with `--memory-limit`; an allocation past
it fails with `mem.Error.OutOfMemory`, and on Wasm it also sizes linear memory
(see [SPEC.md](SPEC.md#memory-limit)):

```sh
./crank run examples/telemetry.crk --backend native --memory-limit 64MiB
```

See the [quickstart](docs/guides/mvp-quickstart.md) and
[compiler guide](docs/guides/compiler-guide.md) for toolchain details and more examples.

For hosted applications, start with the [HTTP client and server library](docs/reference/http-exchange.md)
or the [concurrent service example](applications/crank_http/README.md).
The host can grant [TCP reconnects](docs/reference/tcp-client.md),
[UDP datagrams](docs/reference/udp.md) or [a DNS lookup](docs/reference/dns.md).
A lookup returns addresses without permission to connect. POSIX hosts can
enable [outbound TLS](tools/connected_stream/tls.md) with an explicit CA
bundle and server name.

For TCP programs, use [`./crank-stream`](tools/connected_stream/README.md)
on POSIX or `python crank-stream` on Windows. The interpreter, native,
Clang Wasm and Direct Wasm backends support both the `core:io` relay and
[`core:net`](docs/reference/net.md) with `--network`. Both Wasm backends
use Node and the [hosted `env` imports](HOST-ABI.md#network-channel).
WASI Preview 1 commands can [claim one host-supplied TCP stream](tools/wasi_socket/README.md)
with `--wasi --wasi-socket` and `net.take`. For one guest-initiated dial
or accept, build with `--wasi --wasi-requests` and provide an exact endpoint
grant to the Wasmtime host.

- **One connection.** Use `net.take` for a preconnected stream. The host can
  connect to an exact numeric peer, select it through a [pinned name](tools/connected_stream/names.md)
  or use a socket passed by the supervisor. [Guest requests](tools/connected_stream/guest-endpoints.md)
  let a program dial or accept once under an exact endpoint grant.
- **Several connections in one guest.** Use [ordered batches](docs/reference/net.md#ordered-batches)
  and grant each additional peer with `--also-peer`. The guest keeps its
  state across two to eight successive connections.
- **One guest per client.** Pass a listening socket with `--fd` on POSIX
  or `--shared-socket` on Windows. Add [`--next-peer`](tools/connected_stream/README.md#accept-in-order)
  for each additional client. Serve up to eight guests in order or add
  `--parallel-peers` to admit the full list before running them concurrently.
  On POSIX and Windows, [`--poll-peers`](tools/connected_stream/README.md#multiplex-guest-pipes-and-sockets)
  handles the admitted guests’ pipes and sockets on one event loop.
  [`--peer-workers N`](tools/connected_stream/README.md#start-guests-as-peers-arrive)
  starts guests as peers arrive, with up to 32 ordered grants and at most
  eight active guests.

A `network` permission alone never opens a socket.
For fixed-size messages, [`net.read_exact` and `net.write_all`](docs/reference/net.md)
report how many bytes transferred even when a call fails.

## Validation

[CI](docs/guides/ci.md) describes the Linux, macOS and Windows jobs and
their toolchain requirements. [Benchmark reports](docs/guides/bench-measurement.md)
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

## Documentation

- [Index of all documents](docs/README.md)
- [Language specification](SPEC.md)
- [Implementation roadmap](ROADMAP.md) and [readiness checks](docs/status/production-readiness.md)
- [Ownership and cleanup contract](docs/reference/operational-contract.md)
- [Native C imports and borrowed byte slices](docs/reference/c-interop.md)
- [Native allocator providers](docs/reference/native-provider-runtime.md)
- [Generational pools](docs/reference/pool.md)
- [Emitted-C reuse and its limits](docs/internals/emitted-c-reuse.md)
- [Function effect reports](docs/reference/function-effects.md)
- [Crank HTTP service](applications/crank_http/README.md) with persistent JSON requests over a granted TCP stream
- [Linux HTTP reactor](applications/reactor/README.md) with Crank workers, a C11 host and a Go PostgreSQL adapter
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
- [Formatter application](applications/formatter/README.md), `crank fmt` as a program in Crank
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
