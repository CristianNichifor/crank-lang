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
  limit. The bounded profile still requires byte accounting.
- `--release` controls optimization independently. Running checks,
  tests or documentation commands validates manifest syntax without
  producing build profile evidence. Project settings grant no permissions.
