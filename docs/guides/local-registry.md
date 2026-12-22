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

Keep `crank.toml`, `crank.lock` and `.crank-registry/math` together for
offline builds. Repeating the add restores a missing cache from the
registry and checks it against the lock. A modified cache stops updates.
Use one project writer at a time. Consumer permissions and unsafe policy
remain in force. See [local dependency checks](local-dependencies.md).
