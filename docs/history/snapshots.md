# Which checkout had what

Moved from the [README](../../README.md) on 2026-12-25. For the state of today see
[what works, and its limits](../status/capabilities.md) and the
[roadmap](../../ROADMAP.md#where-the-language-stands).

The [#289 snapshot](https://github.com/CristianNichifor/crank-lang/pull/289)
(`db437c5e`) includes hosted networking, file metadata, two-stage Linux
pipelines, Unicode 16.0 and native and Wasm debuggers. The [#290 snapshot](../status/qualification-290.md) adds
[project editor tasks](../guides/bench.md) and checks the
[migration walkthrough](../guides/migration.md) from an installed toolchain.
See the [qualification matrix](../status/production-readiness.md#general-purpose-candidate)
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

See the [production readiness matrix](../status/production-readiness.md)
for backend coverage, opt-in features and remaining limits. All 35 checks
passed on each of #263 and #264. Nightly changes have separate tests.
