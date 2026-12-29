# Publish a collection to a local registry

Use a directory shared by trusted writers. Publication never contacts a
service or runs a package script. The registry stores a package under
`NAME/X.Y.Z`, alongside a canonical JSON record of the package name,
version, license identifier and source tree digest.

For example, prepare a library directory with `numbers.crk` exporting a
public function and a `crank.toml` like this.

```toml
[package]
name = "math"
```

From that directory run the following command. Choose a registry outside
the project. The package name must also be a valid collection identifier.

```sh
crank publish --registry ../registry --version 1.0.0 --license MIT
```

Use a standalone package without named dependencies or a workspace.
Review every visible Crank source below the project directory before
publishing, including tests and examples. Hidden files and directories
are omitted. Symbolic links are refused. The command accepts a single
license label and records it as supplied. Verify the terms separately.
The command stages a complete release before renaming it into place.
It refuses to replace an existing release. After an interruption,
hidden staging directories can remain and are ignored by resolution.

## Install from a sibling application

From a project with its own `crank.toml`, run

```sh
crank add math --registry ../registry --version '^1.0.0'
crank lock --check
```

Import `"math:numbers"`. The initial add selects the highest matching
[stable version](registry-versions.md). The command checks the tree against
the record and writes the selected version and license into the lock
origin. Digests detect changes relative to the record and lock. Trust in
the first record comes from the registry directory's access controls.

Subsequent adds reuse a compatible locked version. Provide the desired
range again with `--update` to select a new version. The lock pins one
concrete version per collection. A conflicting range fails without an
explicit update. No transitive dependency resolver is involved.

## Preview the selected release

From the same project, preview the initial installation or a later update.

```sh
crank add math --registry ../registry --version '^1.0.0' --dry-run
crank add math --registry ../registry --version '^1.0.0' --update --dry-run --json
```

The [preview report](local-dependencies.md#preview-a-local-addition-or-update)
includes the selected `origin` (for example `registry+1.0.0#MIT`) and
`previous_origin`, which is null on the first add. The `cache` field
describes what a real add would do.

| Cache action | Meaning |
| --- | --- |
| `install` | Create the first snapshot for this collection. |
| `reuse` | Keep the verified cache for the selected pin. |
| `restore` | Recreate a missing snapshot after matching its metadata and tree to the lock. |
| `replace` | Change the selected pin after an explicit update. |

A restore reports `changed` even when the manifest and lock bytes stay
the same. A compatible pin with a complete cache can be previewed offline
without `--update`. Selecting a new version requires the registry directory.
Use a local path. Preview refuses URLs and network share names. It checks
uncached sources in temporary storage and leaves the project, registry
and cache untouched. To apply the selection, repeat the command without
`--dry-run` and `--json`. Crank checks the inputs again.

## Keep the project available offline

Keep `crank.toml`, `crank.lock` and `.crank-registry/math` together for
offline builds. Repeating the add restores a missing cache from the
registry and checks it against the lock. A modified cache stops updates.
Use one project writer at a time. Consumer permissions and unsafe policy
remain in force. See [local dependency checks](local-dependencies.md).

If the compiler pin changed while a cache was missing, restore the exact
locked snapshot first. This leaves the manifest and lock untouched.
After restoring all missing snapshots, run `crank lock --check`, review
the changes and run `crank lock` before updating dependencies.
