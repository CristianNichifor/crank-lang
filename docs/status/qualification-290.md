# General-purpose qualification for #290

On 2026-12-23 the [merged compiler](https://github.com/CristianNichifor/crank-lang/pull/290)
at `93f0549d` met G0 and the scoped team criterion F23. These results belong
to tree `ca50c7cee3f84798da8ca257b0159ec002d21c45` only. PR head
`f17dc96b`, test merge `ee5f86d6`, nightly `c8217ea3` and the merge into
dev all have this tree. The baseline was dev `db437c5e`, equivalent to
nightly `fc4866c7`. The [migration guide](../guides/migration.md) and
[application matrix](production-readiness.md#general-purpose-candidate)
describe the supported workflows.

## Runner evidence

All 31 PR checks passed. The [release verifier](../design/full-language.md#ci-tree-check)
checked 21 original ZIP digests, the recorded checkouts, test inventories,
scoped team results and costs. Runners used Python 3.14.0 and Node 24.11.1.

| Host and CI run | Clang | Coverage | Exclusions reviewed |
| --- | --- | --- | ---: |
| [Linux x64](https://github.com/CristianNichifor/crank-lang/actions/runs/51204444542) | 22.1.8 | 12 unit shards, four corpus shards, Wasmtime | 59 |
| [Linux ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/51204444542) | 22.1.8 | Same matrix, including four WASI TCP batch tests | 59 |
| [Windows](https://github.com/CristianNichifor/crank-lang/actions/runs/51204487626) | 20.1.8 | Four unit shards, 1,136 corpus executions, 21 directory adapter probes | 402 |
| [macOS ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/51210015846) | 23.1.7 | Two shards, 5,143 unit passes, 568 corpus executions | 226 |

The [Windows ARM64 SDK probe](https://github.com/CristianNichifor/crank-lang/actions/runs/51204444699)
exercised native team startup, cancellation and drain. Its scope is limited
to the C host. GitHub cancelled macOS shard 1 before dispatch because of
capacity. Only that shard was rerun. The retained shard 0 log has the same
digest under both job IDs.

## What the exclusions mean

The 746 exclusions are individual test, fixture or subtest records.
The Linux inventories include tests for other hosts, CPU-specific paths
and optional tooling. Windows and macOS lack some cross-compilers,
debuggers, Linux facilities and Wasmtime bindings. Darwin additionally
has experimental binding rules, Mach-O debug paths and wrapped bitcode.
Native Mach-O linking and the opt-in generated Darwin client passed on macOS.

Four Windows operations skipped in the normal environment passed in the
[separate Node adapter step](https://github.com/CristianNichifor/crank-lang/actions/runs/51204487626/job/158155442494).
They covered independent writes and sync, traversal, held handles and
concurrent directory writes. All remaining operations in the grouped
inventory passed in their assigned jobs. The six [files omitted before
Windows discovery](../design/full-language.md#ci-tree-check) still require
a POSIX shell, the resource module, WSL or additional reference compilers.
A pass on another host does not establish Windows behavior.

## Local cross-checks

The five showcase programs, HTTP and KV checks yielded 53 tests and 859
subtests on Linux x64. The pending-deletion case requires Windows. Both
HTTP entry points passed across engines. Nineteen further workflow commands
passed, including offline package use and simulation replay. The browser
fixture simulates a canvas. Only Linux measured pipe occupancy.

Nine team checks and seven refusal cases passed. Both Node runners reused
one worker for two submissions. On the unused-team workload the Direct
and Clang Wasm operation totals stayed at 7,887 and 2,101 respectively.
The [Cachegrind gate](https://github.com/CristianNichifor/crank-lang/actions/runs/51204444545)
passed. The [competitor measurements](https://github.com/CristianNichifor/crank-lang/actions/runs/51210019666)
are the starting point for Phase A. The 50k emitted-C timing run hit its
300-second deadline. It supplies no valid median.
