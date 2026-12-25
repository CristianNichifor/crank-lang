# Start a Crank project

Use the path to the `crank` launcher from this checkout, or put its directory
on your command search path. From any writable directory, run

```sh
crank new hello-world
cd hello-world
crank check
crank run
crank test --backend all
```

The example prints `42`. Its test exercises the same function as the entry
point. The four-engine command requires the native and Wasm toolchains.
Use `crank test` for the interpreter alone. See [project entry selection](project-entry.md).

After creating the files, `new` and `init` print the commands to try next.

```text
Created crank.toml and main.crk in hello-world

Next commands:
  cd hello-world
  crank check
  crank run
  crank test
```

The interpreter runs each listed command, so Python is the only requirement.
The `cd` line is omitted when the project is the current directory. A
directory name with spaces or shell characters is quoted for a POSIX shell,
or in double quotes on Windows. The commands assume `crank` is on your
command search path. `crank --help` lists every command by task.

For a directory you already have, run `crank init` inside it or pass the
directory to `crank init PATH`. Both commands accept `--name my_package`
to override the directory name. Use this when the directory name contains
spaces or starts with a digit. The name follows the manifest's `[package]`
rules.

Both commands create `main.crk` and `crank.toml`. The project requests only
the `output` permission used by `print`. It has no named dependencies and
needs no lockfile. Neither command initializes version control, downloads
packages or runs code. Existing source files under the new manifest now
use its permissions and project root unless a closer manifest applies.

A library that brings C is linked only after you accept it. The new
`crank.toml` accepts none. For a library `fast` in a folder beside the project:

```toml
[package]
name = "hello_world"
allow-c = ["fast"]

[collections]
fast = "../fast"
```

See [add a local dependency](../guides/local-dependencies.md#a-library-that-brings-c).

## Directory behavior

- `new` creates one directory under an existing parent. An existing
  destination is an error, even if it is empty.
- `init` preserves nearby files. It refuses to proceed if `main.crk`,
  `crank.toml` or `crank.lock` already exists, including dangling links.
- Use paths without `..`, linked directories or Windows junctions. For
  a system path with a symlink, change into the real parent first.
- Each output is created exclusively. The pair is not an atomic filesystem
  transaction. Use a directory you control and avoid concurrent edits.
  After a write failure the tool attempts to remove its own files. Check
  the directory after an interruption. A newly created directory can
  remain, so use `init` to retry in an empty one.
