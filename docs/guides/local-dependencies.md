# Add a local dependency

Suppose `app/crank.toml` describes your application and
`shared/numbers.crk` exports a function. From `app`, run

```sh
crank add math --path ../shared
crank lock --check
```

Import `"math:numbers"` in your application and call the function through
`numbers`. The command looks up the nearest enclosing `crank.toml`.
It resolves the directory relative to the working directory, then writes
the path relative to the manifest where possible. Commit both
`crank.toml` and `crank.lock`. Keep the dependency at the same relative
location when rebuilding offline.

To review changes in CI or from an installed toolchain, run
`crank lock --check --json`. Read the [lock report](../reference/collections.md)
even on a nonzero exit. A stale report lists the changed files with their
old and current digests. A missing lock has its own status. For a cached
Git or registry collection, restore the pinned files before requesting an
update with `crank add`. If a cache directory is missing and matches a
recorded pin, the error includes a restore command with the exact commit
or release. Replace `REPOSITORY` with the original Git location or
`DIRECTORY` with your local registry path. The check leaves the cache
and lock untouched.

The command adds one entry to `[collections]`, hashes the root's Crank
sources and prints its tree digest. It preserves comments and line endings.
Use a normal `[collections]` table for automatic edits. Inline tables and
dotted keys need a manual edit first. A dependency must contain Crank
sources. It cannot contain the project, overlap another named dependency,
replace a built-in root or reuse a name for another directory.

## Trace local collection dependencies

Run `crank lock --graph` from the project directory or pass a project
directory or source path after `lock`. Add `--json` for the manifest,
roots, directed edges, diagnostics and an `ok` flag. This command reads
local manifests without fetching packages or writing a lockfile.

Tools can read `problems` in the same order as the diagnostic messages.
Each `missing`, `invalid` or `conflict` problem includes a `chain` of steps
from the project. Each step gives the declaring `manifest`, collection
`name` and resolved `root`. A conflict adds the competing `other_chain`.
An invalid dependency gives its own `manifest` and `reason`. An `entry`
problem gives the reason the trace could not start.

The trace follows each named root's own `crank.toml` in breadth-first
order, sorting names within each manifest. It visits each directory once
and lists every edge, including cycles and repeated references to shared
dependencies. The entry project's mapping wins. Otherwise the shortest
chain wins, with ties broken alphabetically by the names along the chain.

If a name points to different directories, the trace follows the winning
mapping and reports both chains for each distinct conflicting directory.
It exits 1. Missing directories and invalid manifests also fail the check.
Within one manifest, two names for the same directory are a table error
even if that directory is missing.

The trace inventories declared dependencies. It neither selects registry
versions nor verifies the contents of `crank.lock`. Run `crank lock --check`
separately for that. Collection overrides are unavailable in graph mode.

## Use transitive local roots

The [parcel workspace](../../applications/parcel_workspace/README.md)
walks through migrating two shipping tools and updating a shared rate
without changing both tools at once.

Suppose `app`, `parser` and `tokens` are sibling directories. You can let
`parser` declare its own dependency on `tokens`. Put this in `parser/crank.toml`.

```toml
[collections]
tokens = "../tokens"
```

By default, `app` must also map `tokens` to build a program that uses it.
To follow the local manifests instead, use this `app/crank.toml`.

```toml
[collections]
parser = "../parser"

[resolution]
transitive = true

[permissions]
project = ["output"]
```

Both the app and the parser can now import `"tokens:item"` from
`tokens/item.crk`. The app grants itself output. Both libraries have
empty grants because their lines are absent. When the walk adds indirect
names, the entry must provide a `[permissions]` table. An empty table is
valid. Dependency grants, approvals and lockfiles have no effect.

Before enabling this setting, run `crank lock --graph` and review every
directory, including paths outside the project. Only local directories
are supported. Resolve conflicting names at their declaring manifests.
A build rejects conflicts even when a trace can show a preferred path.
Two explicit names for a single directory are also invalid across the
combined table. You cannot override a mapping with `--collection`.

Run `crank lock --check` to review changes, then `crank lock` to update the
entry lock. Commit both files. Moving a declaration from the entry to a
dependency preserves pins if the combined table and inputs stay identical.
To return to direct resolution, restore all required mappings in the entry
and remove the setting. Older compilers reject the `[resolution]` table.

With transitive resolution enabled, `crank add NAME --path DIR` can add or update
a direct root if only that root's pin changes. To change several roots or
edit an indirect mapping, review the declaring manifests and use
`crank lock`. Git and registry additions and restores require direct mode.

## Restore a checkout with several missing caches

Run `crank lock --check` to list the restore commands in collection name
order. A missing local directory must be fixed first. The text and JSON
diagnostics respect collection overrides and only suggest restores for
missing directories that match the lock.

Use the original [Git](git-dependencies.md) or [registry](local-registry.md)
add command for each missing cache, in either order. The repository or
registry must provide the pinned sources. Preview each command with
`--dry-run` and look for the `restore` action. Restoring one cache preserves
the exact manifest and lock bytes, even while other pinned caches are absent.

A preview reports `current` for a verified cache even when other caches
are missing. Both the preview and a successful `crank add` list remaining
restore commands in collection name order. Replace `REPOSITORY` or
`DIRECTORY` with the original location.

For automation, read `pending_caches` from `crank lock --check --json`
even on exit 2. A successful Git or registry `--dry-run --json` report
uses the same field for caches that would remain absent after the add.
Each entry has a `name`, a `kind` of `git` or `registry` and a `revision`
containing the pinned commit or version. Check `status` too. A missing local
dependency leaves the list empty until you repair its path.

Keep local path dependencies available throughout. Missing local directories,
changed pins and modified sibling sources still stop the restore. Once all
caches are present, run `crank lock --check` before updating any dependency.

## Preview a local addition or update

Use `--dry-run` before editing the project. The first example checks a new
collection. The second checks an update to an existing pin.

```sh
crank add math --path ../shared --dry-run --diff
crank add math --path ../shared --update --dry-run --json
```

The preview runs the same inventory and policy checks as a real local
addition. It shows which files would change without staging or writing
them. [Git](git-dependencies.md) and [local registry](local-registry.md)
previews can use temporary directories outside the project. Removing the
preview flags runs the checks again, so intervening edits can change the result.

Use `--dry-run --diff` to see the proposed lines in `crank.toml` and
`crank.lock` for any of the three sources. This also shows a change of
Git commit or registry version when the source bytes are identical.
The terminal display escapes controls. With `--json`, the optional
`diff` string contains the unified diff with original line endings.
It is empty when neither project file changes. A missing cache may
still need restoring, so check the cache action separately.

For tools, `--json` requires `--dry-run`. The output is one
`crank.add.preview` object with `schema_version` 1. Success exits 0
with `status` set to `changed` or `current`. The `manifest` and `lock`
records each give the path, a `changed` flag and SHA-256 digests of
the exact `before` and `after` bytes. Compare `previous_tree` with
`tree` for the requested pin. Each entry in `changes` gives a `source`
or `c_input` kind, its root-relative path and both digests. A missing
value is null. A refused preview exits 1 with `ok` false, `status` set
to `error` and a list of `diagnostics`.

## Apply an update

After reviewing changes in the dependency, update just its pin with

```sh
crank add math --path ../shared --update
crank lock --check
```

The update flag accepts changed sources at the same root. If another pin
or the compiler changed, review those differences separately before running
`crank lock` to refresh the whole project. Adding a local path never fetches
code or edits permissions. Review roots containing `unsafe` or `extern`
manually with the [existing package policy](../reference/collections.md).
The command checks the source inventory and policy. Run `crank check` on
the consuming program to check imports and types.

Run one project writer at a time. The command stages both files and replaces
the lock first. If manifest replacement fails, it restores the prior lock.
A process interruption between replacements can leave an extra pin.
Inspect both files and run `crank lock --check` before proceeding.

## A library that brings C

A library with a `c-inputs.toml` links C code into your program. `crank add`
then stops, lists each C input with its version and license, and prints the
lines to write. After reviewing the library, add them to `crank.toml` yourself:

```toml
[package]
name = "app"
allow-c = ["fast"]          # link the C that the library "fast" brings
allow-unsafe = ["fast"]     # and accept its unsafe code

[collections]
fast = "../fast"
```

Run `crank lock` and commit both files. If another library imports `fast`, you
still list it here: only the program can accept C. The error E805 prints the
same line. Such a program builds for Linux with `--target native` only. The
rules are in [SPEC.md](../../SPEC.md#c-inputs-of-a-library).
