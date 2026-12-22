# Add a local dependency

Suppose `app/crank.toml` describes your application and
`shared/numbers.crk` exports a function. From `app`, run

```sh
crank add math --path ../shared
crank lock --check
```

Import `"math:numbers"` in your application and call the function through
`numbers`. The command looks up the nearest enclosing `crank.toml`.
It resolves the directory relative to the working directory, then writes
the path relative to the manifest where possible. Commit both
`crank.toml` and `crank.lock`. Keep the dependency at the same relative
location when rebuilding offline.

The command adds one entry to `[collections]`, hashes the root's Crank
sources and prints its tree digest. It preserves comments and line endings.
Use a normal `[collections]` table for automatic edits. Inline tables and
dotted keys need a manual edit first. A dependency must contain Crank
sources. It cannot contain the project, overlap another named dependency,
replace a built-in root or reuse a name for another directory.

After reviewing changes in the dependency, update just its pin with

```sh
crank add math --path ../shared --update
crank lock --check
```

The update flag accepts changed sources at the same root. If another pin
or the compiler changed, review those differences separately before running
`crank lock` to refresh the whole project. Adding a local path never fetches
code or edits permissions. Review roots containing `unsafe` or `extern`
manually with the [existing package policy](../reference/collections.md).
The command checks the source inventory and policy. Run `crank check` on
the consuming program to check imports and types.

Run one project writer at a time. The command stages both files and replaces
the lock first. If manifest replacement fails, it restores the prior lock.
A process interruption between replacements can leave an extra pin.
Inspect both files and run `crank lock --check` before proceeding.
