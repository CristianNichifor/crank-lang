# Check program output against a snapshot

From the checkout run the [round-robin simulation](../../applications/simulation/README.md)
against its committed output. Both commands compare the same bytes.

```sh
./crank snapshot simulation applications/simulation/main.crk --memory-limit 64
./crank snapshot simulation applications/simulation/main.crk --memory-limit 64 --backend native
```

The default backend is the interpreter. Other choices are `native`, `wasm`
and `direct-wasm`. Like `run`, this command can omit the source path
[inside a project](../reference/project-entry.md). Put guest arguments
after `--`. The process inherits the working directory, standard input and
standard error. The launcher uses ordinary `run` permissions. Guest effects
still happen, so choose a deterministic program and control its inputs.

## Record or replace a baseline

After reviewing the intended change, explicitly request an update.

```sh
./crank snapshot simulation applications/simulation/main.crk --memory-limit 64 --update
git diff -- applications/simulation/snapshots/simulation.snap
```

The name selects `snapshots/NAME.snap` beside the source. Use up to
80 lowercase ASCII letters, digits, underscores or hyphens, beginning
with a letter or digit. Avoid reserved device names. Choose separate
names for different programs in the same directory.

Comparison returns zero for identical bytes. A missing file, a nonzero
program status or different bytes fail the command. The first difference
is reported as a zero-based byte offset. Line endings and trailing bytes
count. For binary stability mark tracked snapshot files with `-text`
in Git attributes.

The command spools stdout to temporary storage. Allow enough disk space for
the output and a second copy during an update. Only `--update` creates or
replaces a baseline, after a successful run. Replacement uses a staged file
on the same volume. Linked snapshot directories and files are refused.
Use a directory you control and avoid concurrent writes during the run.
