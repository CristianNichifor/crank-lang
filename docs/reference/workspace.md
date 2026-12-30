# Work with several projects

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
crank workspace doc --json
crank workspace run --backend interpreter
crank workspace test --backend all
crank workspace bench --repeat 3 --json
crank workspace build --target native -o artifacts
crank workspace lock --check
```

By default each command visits all members. To work on fewer projects,
give the exact path from `members` after the action. Repeat `--member`
to select more than one project.

```sh
crank workspace test --member tools/client
crank workspace lock --check --member tools/client --member apps/client --json
```

The second command checks `apps/client` first because it appears first
in the manifest. Paths stay relative to the workspace root even when
invoking the command from a subdirectory. Unknown or repeated selections
fail before any member runs. The whole root manifest is validated, but
only selected projects need to be present on disk.

Each member has its own `crank.toml` and [project entry](project-entry.md). Paths use forward
slashes, are relative to the workspace root and must stay below it.
List each directory once. Absolute paths, empty components, `.`, `..`,
linked directories and linked manifests are rejected. The member list
must be nonempty. The only key in `[workspace]` is `members`.

The command checks every selected directory, manifest path and entry path
before starting work. It runs a separate compiler process in each selected
member directory in list order. All actions except `lock` stop at the first
failure. Each process uses its own package, permissions, collections and
lockfile. Workspace membership grants no access to another project.
Run `crank lock` separately in each member when updating pins.

`workspace lock` requires `--check` and writes nothing. It runs
`crank lock --check` in every selected project, even after a failure,
so one run names each missing or stale lockfile. It exits 0 when every
selected lockfile is current, 1 when one is missing or stale and 2 when
a member cannot be checked. With `--json`, the report has the same shape
as for `doc`, and each `result` is the member's `crank.lock.check` object.
If a checker cannot start or its JSON report disagrees with its exit
status, the member receives an `error` result with a diagnostic. The
workspace keeps earlier results, checks the remaining members and exits
2. Fix the checker failure before deciding which pins need updating.

`run` and `test` default to the interpreter. `run` executes each selected member
without guest arguments and with standard input closed to new data.
Guest output goes directly to stdout, in member order. Choose only trusted
members. A nonzero program exit stops the sequence and returns its status.
Use a single project's `crank run` for interactive input or guest arguments.

`doc` checks documentation without executing examples. Use `--target`
to select a platform. [`bench`](../guides/bench.md) requires an explicit
repeat count from 1 to 100 for each output-only native program. Both
`doc` and `bench` accept `--json`. Their report has an overall `ok` value
and a `members` array in invocation order. Each entry contains the
`member` path and its ordinary command report under `result`. The array
includes the first failing member. Membership errors before startup return
an empty array and `diagnostics`. Progress messages go to stderr.

Use `--memory-limit` for run, test, build and bench. Build and bench also
accept `--profile` with the same choices as their individual commands.
Build defaults to both targets and
writes beneath `outputs/workspace` in the workspace root. An explicit
`-o` is relative to the invocation directory. The example creates
`artifacts/apps/client` and `artifacts/tools/client`. Choose a dedicated
output directory outside the member projects.

The ordinary [project commands](project-entry.md) still select one entry.
Only `crank workspace` visits the member list. From inside a member the
nearest manifest is that member's own file.
