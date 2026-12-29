# Check project budgets

Use `crank check FILE --budgets` to enforce size and review limits in CI.
Set one or more limits in the nearest `crank.toml` at or above the entry
file. Each limit is an inclusive, nonnegative integer. For example, a team
that wants to review every new unsafe block could start with these limits.

```toml
[budgets]
max-file-lines = 600
max-function-lines = 80
max-unsafe-blocks = 0
max-retained-checks = 20
```

```sh
./crank check src/main.crk --budgets
./crank check src/main.crk --budgets --json
```

Only the entry and imported files owned by the project count. Files in other
collections, bundled modules and unrelated files in the directory are excluded.
Source limits include unused declarations.

| Limit | Measurement |
| --- | --- |
| `max-file-lines` | Physical lines per source file, including comments and blank lines. A final newline ends the last line. |
| `max-function-lines` | Lines per named function with a body, from `fn` (or `extern` for a C callback) through the closing brace, inclusive. A multiline signature counts. Tests and bodyless declarations have no function limit. |
| `max-unsafe-blocks` | Total unsafe blocks written in project sources, including tests. Each generic body counts once. |
| `max-retained-checks` | Total distinct project source locations where the native backend keeps an element bounds check, excluding tests. As in `crank bounds`, any checked specialization makes its site count. |

Only the retained-check limit runs native C generation in memory. It writes no
artifact and requires no C compiler. Use `crank --explain-checks FILE` to inspect
the reasons for retained checks. A retained check may be necessary for correctness.

A successful language check prints the observed values and configured limits.
Exceeding any limit gives exit status 1. In JSON, `budgets.limits` and
`budgets.observed` map the configured keys to numbers. For per-file and
per-function limits the observed number is the maximum. Each entry in
`budgets.violations` has `key`, `actual` and `limit`, plus `file` for a source size
violation and `line` and `function` for a function violation.

When Crank automatically checks both target variants, `budgets.native` and
`budgets.wasm` each hold a report. A violation on either target fails the
command. The Wasm report lists the native-only limit under `skipped`. A
Wasm-only check with that limit configured fails because it lacks native
evidence.

The flag requires a fresh check and at least one configured limit. It cannot
be combined with `--watch`, `--cache on` or `--cache verify`. Ordinary checks
do not enforce limits. Unknown keys and invalid limits give E414.
