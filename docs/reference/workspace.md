# Check, test and build a workspace

A workspace lists projects to process together. A directory can contain a
workspace without having a program of its own. For example, put the
following in the root `crank.toml` for two projects created with
[`crank new`](project-creation.md).

```toml
[workspace]
members = ["apps/client", "tools/client"]
```

Run these commands at the root or in a subdirectory whose nearest
`crank.toml` is this file.

```sh
crank workspace check
crank workspace test --backend all
crank workspace build --target native -o artifacts
```

Each member has its own `crank.toml` and `main.crk`. Paths use forward
slashes, are relative to the workspace root and must stay below it.
List each directory once. Absolute paths, empty components, `.`, `..`,
linked directories and linked manifests are rejected. The member list
must be nonempty. The only key in `[workspace]` is `members`.

The command checks membership and entry paths before starting work. It
runs a separate compiler process in each member directory, in list order,
and stops at the first failure. Each process uses its own package,
permissions, collections and lockfile. Workspace membership grants no
access to another project. Run `crank lock` separately in each member
when updating pins.

The test default is the interpreter. Build defaults to both targets and
writes beneath `outputs/workspace` in the workspace root. An explicit
`-o` is relative to the invocation directory. The example creates
`artifacts/apps/client` and `artifacts/tools/client`. Choose a dedicated
output directory outside the member projects.

The ordinary [project commands](project-entry.md) still select one entry.
Only `crank workspace` visits the member list. From inside a member the
nearest manifest is that member's own file.
