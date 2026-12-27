# Running a project

Inside a project with `crank.toml` and a configured or default entry,
omit the source path for these commands. Here `crank` is on the command
search path.

```sh
crank check
crank check --watch
crank run -- first second
crank test --backend all
crank build --target native -o artifacts
crank doc --json
crank bench --repeat 5 --json
```

Crank looks for the nearest `crank.toml`, starting in the working directory
and moving up one directory at a time. It selects the [configured entry](build-defaults.md) or the regular file
`main.crk` beside that manifest. A missing entry or a symbolic link there
stops selection. Crank never falls through to an enclosing project.
An unconfigured directory containing only `main.crk` needs an explicit
path unless it belongs to a project higher up.

The commands use the same source, [collection roots](collections.md),
permissions and lock checks as passing that entry explicitly. Selection
leaves the working directory unchanged. For example, `-o artifacts` above
writes relative to the invocation directory. Everything after `--` in
`crank run` goes to the program.

To see the selected entry and where its settings come from, run
[`crank env --target native`](build-defaults.md#inspect-the-settings-with-crank-env)
from the project directory.

Pass a path to choose a different source or test another document.
For example, `crank test docs --docs` still checks examples in the given
directory. `crank test` alone runs the selected entry's tests. It does
not search the project for other test files.

[Benchmarking](../guides/bench.md) requires an output-only program.
[Snapshot comparison](../guides/snapshots.md) also uses the project entry
when you supply only a snapshot name.
