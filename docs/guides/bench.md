# Time a native program

From the repository root, run

```sh
./crank bench examples/telemetry.crk --repeat 5
./crank bench examples/telemetry.crk --repeat 5 --json
```

In a [project](../reference/project-entry.md), use `crank bench --repeat 5`
with the installed toolchain. Omitting the file selects the nearest
project's entry. Supply an explicit count from 1 through 100.

Benchmarking uses the native build profile and memory limit from the
project. Pass `--profile hosted` or `--profile bounded` and
`--memory-limit BYTES` to override those settings. A bounded executable
requires a limit. A freestanding target has no hosted executable to time.
The JSON report includes the effective `profile` and `memory_limit` in
bytes. A missing limit appears as `null`.

Crank checks the source, builds a native release executable once with
Clang in a temporary directory, then starts a fresh process for every
sample. Each interval includes process startup, pipe handling and shutdown.
Compilation is excluded. No warmup samples are discarded. The command
reports all elapsed times and the minimum in nanoseconds. Compare samples
on the same machine and toolchain. For tiny workloads, startup may dominate.

Use a trusted, deterministic program with a `main` function. Project
permissions still apply. The benchmark checks the program's host uses
and permits only output. It passes no guest arguments, disconnects stdin
and captures stdout and stderr separately. Each stream has a 1 MiB limit
per execution. The command fails on a nonzero exit, a trap, a run longer
than 30 seconds, excess output or any byte difference from the first
run on either stream. A native executable runs under your user account.

With `--json`, successful reports contain `ok`, `backend`, `release`,
`samples_ns`, `min_ns`, `stdout_sha256` and `stderr_sha256`. The two hashes
identify the raw output, including line endings. Guest bytes never enter
the report. Compilation and execution failures return status 1 with
`ok` false and a `diagnostics` array of messages. Invalid command syntax
uses the normal CLI usage error.

## From an editor

The [task template](../../tools/editor/tasks.json) contains two VS Code
process tasks. Copy the tasks into a trusted project's `.vscode/tasks.json`
and make sure the installed `crank` launcher is on the editor's search path.
On Windows use a Python command and prepend the path of the installed
`crank` script to each argument list. Save the current Crank source before
running either task. Both commands use the file's directory as their working
directory.

- **Crank test current file** runs the embedded tests across four engines.
- **Crank benchmark current program** prints five samples as JSON.

Both tasks execute code only when invoked. Use [snapshots](snapshots.md)
to check output against a reviewed baseline across revisions.
