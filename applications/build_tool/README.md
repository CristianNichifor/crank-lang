# Build tool

```sh
./crank build applications/build_tool/main.crk --target native --release -o outputs/build-tool
cd my-project
../outputs/build-tool/program
```

The program reads `build.targets` in the working directory and runs the commands of what is
out of date, each after what it needs:

```text
# A # starts a comment.
target all
    needs app

target lib
    inputs src/lib.c src/lib.h
    outputs lib.o
    run cc -c -o lib.o src/lib.c

target app
    needs lib
    inputs lib.o src/main.c src/lib.h
    outputs app
    run cc -o app src/main.c lib.o
```

| Key | Values |
| --- | --- |
| `target` | the name; the lines up to the next `target` belong to it |
| `needs` | targets that come first |
| `inputs` | files that the command reads |
| `outputs` | files that the command makes |
| `run` | the program and its arguments, one command for each target |

Blanks part the words. A word in double quotes may hold blanks and `#`, and `\"` and `\\`
there. No shell sees the command, so `*`, `>` and `$` mean nothing. A file is a plain path
beneath the working directory: `src/a.c`, not `./src/a.c` or `../a.c`. `needs`, `inputs` and
`outputs` may come again. A target without a command stands for the targets that it needs.

## Usage

```text
build_tool [--list | --dry-run] [--jobs N] [--file NAME] [TARGET...]
```

Without a `TARGET` all are meant. `--list` prints the names in the order of the build,
`--dry-run` the commands that would run. `--file` reads another file than `build.targets`.
`--jobs N` runs up to N commands at once, from 1 to 128; without it one runs at a time.

Every mistake in the file is said before anything runs, in the order of the lines, as
`file:line:column: message`: an unknown key, a target that is missing or there twice, a cycle with
its way (`a -> b -> a`), an input that no target makes and that is not there, an output of
two targets, an input made by a target that is not needed. If a target repeats a
`needs` entry that closes a cycle, the tool reports the cycle once at the first such entry.

The status is 0, or 1 when a command failed, or 2 when the tool itself stopped, with the reason on standard error.

## Several commands at once

With `--jobs 2` or more, the tool queues targets once all their prerequisites are made.
When more than one target is ready, it starts them in the order shown by `--list`, up to N
running commands. The tool says each command when it has ended, followed by all that it wrote to the standard
output, so the output of two commands never mixes. What it wrote to the standard error comes whole as well, at the
same moment. The order is that of the ends, and it can differ from one build to the next. These commands
read an empty standard input, and at most 16 MiB of each stream are kept. Once the tool
observes a failure, it stops starting commands. This includes a command that fails to
start, a nonzero exit, or a command whose declared output cannot be read. The tool waits
for commands already running, reports their results and saves their successful outputs
for the next build. When the tool stops itself with status 2, it kills running commands.

With one job nothing of this holds: the tool says the command first, and the command has the standard streams of the tool.

## What is out of date

A target is made again when its command, the content of an input, or the outputs of a target
that it needs are not what they were, or when its own outputs are gone or changed. Times
of files do not count. What was there is in `build.targets.state`, written after each command that ran, in one
step that a crash cannot cut in two. Without that file everything is made again. The digests have
64 bits (FNV-1a) and keep off accidents, not an attacker.

On load, each saved name selects a slot in the current plan. If several
valid lines name one target, the last wins. A save walks the plan's borrowed
name and index pairs in declaration order. It skips missing records and
drops names that no longer appear in the plan. This costs one optional
record per target, even on an empty first build.

The tool reserves the selected target file's name followed by `.state` for its own records.
For example, with `--file dir/tasks`, declaring `dir/tasks.state` as an input or output
is an error before any command runs. Choose a different path for generated files.
Otherwise saving the records could overwrite a command's output or change its own input.

A command that fails ends the build. What was made before it stays made, and the next build
goes on there. `--dry-run` takes it that a target that runs changes its outputs, so a build
can run fewer commands than it says.

## Limits

- With `--jobs` a long command says nothing until it has ended.
- Native only: Wasm cannot start programs (E209). The tests in `checks.crk` run on all backends.

The code in `plan/` takes the target file apart and may use nothing of the host. `oracle.py`
is a model that shares nothing with the program.

```sh
python3 -m unittest tests.test_build_tool
./crank test --backend all applications/build_tool/checks.crk
```
