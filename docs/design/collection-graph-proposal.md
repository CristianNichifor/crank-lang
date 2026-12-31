# Transitive collections from local manifests

Status: partly built.

- Built: offline [union validation](../../crank_lang/tooling/collection_graph.py)
  and [parity fixtures](../../tests/test_collection_graph_parity.py).
- Not built: opting a project into transitive import resolution and locking.

Today [`crank lock --graph`](../guides/local-dependencies.md#trace-local-collection-dependencies)
can show that `app` names `parser` and `parser` names `tokens`. To build
that program, `app` must also map `tokens`. Let the entry project opt in to
using the checked graph as one flat collection table. Keep direct resolution
as the default, with no additional directory walks.

## Resolution contract

1. Start at the entry's nearest manifest. Reuse the
   [offline walk](../../crank_lang/tooling/collection_graph.py). Resolve each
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
roots should produce identical lock bytes. An edge change that leaves
the table unchanged needs no new pin. Revalidate the graph before cache
reuse, including previously absent manifests. Preserve imported-file
verification at build time and full comparison in `lock --check`.

## Decisions before implementation

- Approve a persistent entry setting (suggested `[resolution]` with
  `transitive = true`) and global visibility of indirect names? Older
  compilers reject the new table. Requiring direct declarations for
  imports by the entry would need a separate visibility check.
- Require a permissions table for indirect roots and allow unrestricted
  local path discovery, or also require approved directory boundaries
  before following nested paths?
- Is pinning the resulting table sufficient? If provenance of every edge
  must be reproducible, specify a versioned lock extension before rollout.

## Staging and migration

1. The offline `validated_union` helper checks a completed walk against the
   named root rules. The graph report still shows aliases that are valid
   within separate manifests. The helper rejects them when combining the
   tables and identifies both declaring manifests.
2. Wire one result through lock generation and comparison, compiler,
   incremental sessions and editor. Enable the setting only once these
   agree. Until package editing understands the mode, reject edits before
   writing. Resolve each [workspace member](../reference/workspace.md)
   separately and keep workspace lock checks read-only.
3. Migrate one project at a time. Run `crank lock --graph`, reconcile
   conflicts, record permissions, opt in and remove redundant direct
   mappings. Review `crank lock --check` before regenerating any pins with
   `crank lock`. Commit manifest and lock together. Restore explicit
   mappings before removing the setting to return to direct resolution.

## Acceptance fixtures

The [test harness](../../tests/test_collection_graph_parity.py) supplies
indirect bindings through the existing collection override hook for the
duration of each comparison. The control project maps every root explicitly.
The two inputs must produce identical lock bytes, import observations,
lowered IR and editor diagnostics. The harness also checks that the entry
alone grants permissions and that C pins remain mandatory with `--unlocked`.

The [warm-session fixture](../../tests/support/collection-graph-session.py)
walks the graph before every lookup and compares two cache entries with
a fresh, explicitly mapped program. Adding a root changes the pins even
if no source imports it. Adding a redundant edge leaves the table unchanged
and permits reuse. Moving a root changes the ownership paths in the
permissions table, so the first lookup rechecks and the next one reuses
the answer. Failed imports, stale pins and denied output must leave the
previous generation and lock intact. With Clang and Node available,
the fixture executes the relocated program on native, Clang Wasm and
Direct Wasm and checks the same output as the interpreter.

This fixture supplies the bindings itself. Production sessions still
read only the entry table. Before enabling the proposed setting, connect
the graph walk to all compiler and editor lookups, including changes to
previously absent manifests, and rerun these comparisons through that path.

| Fixture | Required result |
| --- | --- |
| Sibling directories `app`, `parser`, `printer`, `tokens`. Both libraries name `../tokens`. | Reverse declaration order and relocate the tree. Expect one pin for `tokens`, identical output on all backends and the same lock as explicit mappings. |
| Point the second edge to `../v2`, then try a different name for `../tokens`. | Both errors show both paths. Preserve the prior lock byte for byte. |
| `a -> b -> a` in manifests, then in source imports | Finish the walk once per root. Only the source cycle raises E201, including on an incremental check. |
| Add a manifest to a cached leaf naming a missing directory. | Invalidate the result, report the chain and perform no network or lock writes. |
| Two workspace members map `tokens` differently. One dependency requests C access. | No cross-member conflict or inherited approval. Deny unapproved C input even with `--unlocked`. |
