# Transitive collections from local manifests

Status: built.

- Built: [opt-in local resolution](../../crank_lang/frontend/collection_graph.py),
  [warm session checks](../../tests/test_transitive_collection_cache.py) and
  [editor refresh](../../tests/test_lsp_transitive_collections.py).

An entry can [opt in to transitive local roots](../guides/local-dependencies.md#use-transitive-local-roots)
with `transitive = true` in `[resolution]`. The compiler uses the validated
union as one collection table. Direct resolution remains the default.

## Resolution contract

1. Start at the entry's nearest manifest. Reuse the
   [offline walk](../../crank_lang/frontend/collection_graph.py). Resolve each
   path relative to its declaring manifest. Read only the manifest directly
   in each dependency directory. A directory without one is a leaf.
2. Visit directories once, breadth first, sorting names within each table.
   Keep every edge, including returns to the project. Repeated bindings of
   one name to the same resolved directory agree. Keep parent links and
   expand chains only for diagnostics.
3. Reject missing roots, invalid tables and conflicting bindings before
   compiling or replacing a lock, even on unused branches. First discovery
   determines diagnostic order only. Show both chains and resolved paths,
   including when the entry itself supplied the first mapping. For example,
   `project -> parser -> tokens = /src/v1` conflicts with
   `project -> printer -> tokens = /src/v2`. Fix the declarations at their
   sources. Adding a third mapping cannot settle a conflict.
4. Validate the union with the [named root rules](../reference/collections.md#named-roots).
   Reject two explicit names for one directory across manifests, showing
   both origins. Preserve the implicit `project:` binding to the entry
   directory and its existing exception for one explicit name.
5. Freeze the sorted table for all importers and backends. Any module can
   name `tokens:` directly. Keep file identity, visibility and source cycle
   checks unchanged. Reject `--collection` overrides in this mode.

## Authority and pins

Only the entry manifest sets policy. Require an entry `[permissions]`
table when indirect roots appear. Under the [existing rules](../../SPEC.md#permissions-per-library),
a missing line grants nothing, while an absent table leaves every library
unrestricted. Keep existing ownership checks and require entry approval
for `allow-unsafe` and `allow-c`. A dependency's grants, build settings
and workspace membership convey no authority. Apply the same checks with
`--unlocked`.

Use only directories already on disk. Never fetch, choose versions, run
hooks or restore caches during discovery, locking or compilation. Review
the paths before opting in to reading dependency manifests outside the
project. Restore missing sources explicitly.

Reuse [format 1](../../crank_lang/frontend/lockfile.py) with the flattened
names, existing project exclusions, path hints, origins, source and C input
pins. Ignore nested locks. A manually flattened project with identical
roots produces identical lock bytes. An edge change that leaves
the table unchanged needs no new pin. Revalidate the graph before cache
reuse, including previously absent manifests. Preserve imported-file
verification at build time and full comparison in `lock --check`.

## Workspace and migration

Resolve each [workspace member](../reference/workspace.md) independently.
Run `crank lock --graph`, reconcile conflicts and review permissions before
removing redundant direct mappings. A trace can show aliases from separate
manifests. Combining them in one table must still pass `validated_union`.
The [migration guide](../guides/local-dependencies.md#use-transitive-local-roots)
covers lock review and returning to direct resolution.

## Acceptance fixtures

The [test harness](../../tests/test_collection_graph_parity.py) enables
transitive resolution in the entry manifest. The control project maps every root explicitly.
The two inputs must produce identical lock bytes, import observations,
lowered IR and editor diagnostics. The harness also checks that the entry
alone grants permissions and that C pins remain mandatory with `--unlocked`.

The [warm-session fixture](../../tests/support/collection-graph-session.py)
compares two cache entries with a fresh, explicitly mapped program. Adding a root changes the pins even
if no source imports it. Adding a redundant edge leaves the table unchanged
and permits reuse. Moving a root changes the ownership paths in the
permissions table, so the first lookup rechecks and the next one reuses
the answer. Failed imports, stale pins and denied output must leave the
previous generation and lock intact. With Clang and Node available,
the fixture executes the relocated program on native, Clang Wasm and
Direct Wasm and checks the same output as the interpreter.

| Fixture | Required result |
| --- | --- |
| Sibling directories `app`, `parser`, `printer`, `tokens`. Both libraries name `../tokens`. | Reverse declaration order and relocate the tree. Expect one pin for `tokens`, identical output on all backends and the same lock as explicit mappings. |
| Point the second edge to `../v2`, then try a different name for `../tokens`. | Both errors show both paths. Preserve the prior lock byte for byte. |
| `a -> b -> a` in manifests, then in source imports | Finish the walk once per root. Only the source cycle raises E201, including on an incremental check. |
| Add a manifest to a cached leaf naming a missing directory. | Invalidate the result, report the chain and perform no network or lock writes. |
| Two workspace members map `tokens` differently. One dependency requests C access. | No cross-member conflict or inherited approval. Deny unapproved C input even with `--unlocked`. |

## Hosted workspace scaling trial

The [parcel workflow](../../.github/workflows/parcel-workspace.yml) runs
[three workspace sizes](../../tools/bench/parcel_workspace.py) on one
Linux host. Each region has two real [parcel clients](../../applications/parcel_workspace/README.md),
`quote` and `compare`. The clients import shipping and regional rates.
The rates module takes the cheapest offer across all carriers. Every
carrier imports the same regional tariff. Other regions use the same
collection names with independent directories, prices and locks.

| Scale | Members | Carriers per region | Explicit roots per member | Manifest edges per member | Requests per compiler |
| --- | ---: | ---: | ---: | ---: | ---: |
| small | 4 | 2 | 5 | 6 | 84 |
| medium | 8 | 16 | 19 | 34 | 168 |
| large | 8 | 64 | 67 | 130 | 168 |
| tariff | 8 | 64 | 67 | 130 | 48 |

Each size starts a new bootstrapped Python process. After a first check
of every member, the first three trials rotate the edited region through
four rounds. The tariff trial checks one round at the largest graph size.
At every stage it checks **all** members. The other regions provide a
control for changes to an unrelated package.

| Stage | Expected result for the edited region |
| --- | --- |
| warm | Repeat both requests and reuse both answers. |
| broken | Add a missing dependency to the shared tariff manifest. Reject both requests with E296. |
| repair | Restore the manifest. Reuse the previous successful answers. |
| stale | Raise the price of an extra kilogram by 25 cents. Both locks are stale and both requests fail with E802. |
| accepted | Refresh and verify both locks. Recompile and check the new prices. |

Each request compares a fresh compiler invocation in the same process
with the persistent semantic session, alternating which runs first.
The trial requires matching canonical IR hashes including permissions,
and checks both interpreter outputs against the expected price.
For failures it compares the first diagnostic code, text, hint and
source location and verifies that the session published no change.

The job summary shows median milliseconds per request. A separate
`named_collections` probe runs before the pair, so filesystem caches
may already be warm. Fresh and session timings include their own
resolution work. The probe, edits, lock commands, digest computation
and interpreter execution fall outside both compiler timers. Use the
medium and large runs to compare carrier counts at fixed membership.
The artifact includes host and revision information, compiler identity,
individual nanosecond samples, request order and hit or miss outcomes.
Correctness gates the job. Timings are descriptive.

Run the workflow manually or use this small untimed correctness check
from the repository root.

```sh
python3 -I -S crank_lang/incremental/compiler_bootstrap.py tools/bench/parcel_workspace.py --verify-only
```

### Attribute warm requests

Compare `large` and `tariff` at fixed membership and graph size. In the
latter, each carrier quotes six weight bands and the cheapest carrier
changes with the band. The 24 parcels cover weights from 75 to 17,500
grams, including exact thresholds and values just above them. In zone
zero the initial total is 21,645 cents separately or 10,925 together.
The larger source bodies change how much code the compiler checks and
copies. The extra interpreter work stays outside the compiler timings.

After collecting ordinary timings, the workflow launches a separate
one-round [profile replay](../../tools/bench/parcel_profile.py) for each
64-carrier input. The replay still compares every result with fresh IR,
output or a diagnostic. In `large-profile.json` and `tariff-profile.json`
each request includes its phase counts and nanoseconds. The summary
shows all members for the first check and warm repeat, then only the
edited region. The JSON retains all control members.

A standalone graph probe measures one call. A verified warm request
checks the manifest twice, once on either side of returning a private
copy of cached IR. Read the recorded phases together to explain the
difference between those measurements.

- `graph` and `pins` isolate the collection walks and policy pin checks.
  `verify` covers the remaining manifest validation, including source
  and import probes. `identity` checks the compiler runtime.
- `return_copy` measures restoring IR for the caller. A warm hit must
  record one copy, two verifications, two graph walks and two pin checks,
  with no fresh discovery or checking.
- `discovery`, `manifest`, `check` and `snapshot` distinguish discovery,
  constructing dependency manifests, checking and lowering, and storing
  a private snapshot on misses. `other` includes publication and work
  outside those phases.

Each exclusive interval belongs to its nearest named phase. These costs
must sum to the measured total for each request. Medians across requests
can differ from that sum. Use the uninstrumented run for latency and the
profile replay to locate costs.
