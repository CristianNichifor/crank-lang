# Build defaults in crank.toml

Use `[build]` for the project entry and common resource settings. Set
per-target values when a backend needs a different resource budget.

```toml
[build]
entry = "src/app.crk"
profile = "bounded"
memory-limit = "1MiB"

[target.wasm]
memory-limit = "2MiB"
```

With this manifest, `crank build --target native` uses a 1 MiB bound and
`crank build --target wasm` uses 2 MiB. Running
`crank build --target wasm --memory-limit 3MiB` overrides just the limit.
The compiler applies resource settings even when a source path is explicit.
The nearest manifest to that file governs the build.

- An omitted source selects the [project entry](project-entry.md).
  The entry defaults to `main.crk`. Use a relative path with forward
  slashes, no empty, `.` or `..` components and a `.crk` extension.
  A selected entry must be a regular file in this project. Links and
  paths crossing a nested manifest are refused.
- For each setting, an explicit flag wins over the selected target table,
  which wins over `[build]`. The default profile is `hosted`. The two
  other profiles are `bounded` and `freestanding`. A bounded build
  requires a memory limit. A manifest limit is a string with units.
  A freestanding build needs one target and the usual backend checks.
- With `--target both` (the default), a setting in `[target.both]`
  applies to both outputs. Otherwise the native and Wasm defaults for
  that setting must agree. In the example above choose a single target
  or supply one limit explicitly. The Windows C emission target uses
  native settings.
- Selecting `--wasm-memory-pages` explicitly replaces a default byte
  limit. Use 2 to 65,536 pages with `--target wasm` only. You cannot
  combine this flag with `--memory-limit` or the bounded profile.
- `--release` controls optimization independently. Running checks,
  tests or documentation commands validates manifest syntax without
  producing build profile evidence. Project settings grant no permissions.

## Inspect the settings with `crank env`

Run `crank env` before building to see which settings apply and where
they came from. With the manifest above and its entry in place, compare
the Wasm default with an explicit override.

```sh
crank env --target wasm
crank env --target wasm --memory-limit 3MiB --json
```

The first command gets 2 MiB from `[target.wasm]`. The second reports
`memory_limit` as `3145728` bytes and `sources.memory_limit` as `"flag"`.
Both use the bounded profile from `[build]`. Omitting `--target` here
would select `both`, so the conflicting limits need an explicit override.

```text
crank env [FILE] [--json] [--target native|wasm|both]
          [--profile hosted|bounded|freestanding]
          [--memory-limit SIZE | --wasm-memory-pages COUNT]
          [--collection NAME=DIR]
```

Pass a file to inspect its nearest manifest without compiling the file.
Without a file, Crank selects the project entry as for `crank build`.
If there is no manifest either, `env` shows the defaults for `main.crk`
in the working directory, even in an empty directory. To build there,
pass a source path explicitly. Repeat `--collection` to override or add
[named roots](collections.md#named-roots).

The text report shows each setting’s source in parentheses. A manifest
error or conflicting defaults produce a diagnostic on standard error
and exit status 1.

`--json` prints one object with `schema` set to `crank.env` and
`schema_version` set to `1`.

| Field | Meaning |
| --- | --- |
| `entry`, `manifest` | Absolute paths. `manifest` is `null` outside a project. |
| `target`, `profile` | Effective target and resource profile. |
| `memory_limit`, `wasm_memory_pages` | Integer bytes and pages respectively. An unset value is `null`. |
| `sources` | Origin of each of `entry`, `target`, `profile`, `memory_limit` and `wasm_memory_pages`. Values include `flag`, `build`, `target.wasm` and `default`. Equal settings from different tables can give a combined origin such as `build+target.wasm`. |
| `collections` | Named collection roots and the implicit `project` root, each mapped to an absolute directory. |
| `toolchain` | The [compiler version object](../guides/versioning.md) from `crank version --json`. |
| `tools` | Host tool records for `python`, `clang`, `wasm-ld`, `node` and the system linker (`lld-link` on Windows, `ld` elsewhere). Each record has a `path` and `version`. |
| `backends` | For each of `interpreter`, `native`, `wasm` and `direct-wasm`, `tools` lists tool names and `run_tools` lists additional tools used to run a program. |

Version checks can execute host programs found on `PATH`. Use a search
path you trust. A missing tool or unavailable version leaves the
corresponding value `null`. Crank waits up to one second for each version
command to exit and reads only output already available then. Tool
discovery alone cannot tell you whether a particular program will compile
or run on this host.

To compare a checkout with a relocated installation, run both launchers
from the same project directory with the same `PATH` and flags, for
example `env --target native --json`. Compare `manifest`, `entry`,
`collections` and `sources` first. Check `toolchain.source` for `checkout`
or `install`, then compare `toolchain.revision` and `toolchain.compiler`.
The installation contains committed sources, so local edits to bundled
modules can change the compiler digest even at the same revision.
