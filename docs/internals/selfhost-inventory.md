# Inventory the bounded frontend against Python

Use the [lexer](selfhost-lexer.md) and [parser](selfhost-parser.md) stdin
drivers from the same revision as the Python frontend. If needed, prepare
the executables separately from the repository root.

```sh
./crank build selfhost/driver.crk --target native -o out/selfhost-lexer
./crank build selfhost/parser-driver.crk --target native -o out/selfhost-parser
```

The inventory reads source files, pipes their unchanged bytes to each
executable and prints JSON to stdout. It never builds or runs a corpus
program. Reproduce the hosted baseline from the repository root.

```sh
python3 -m tools.checks.selfhost_inventory \
  --lexer out/selfhost-lexer/program --parser out/selfhost-parser/program \
  --baseline
```

The hosted baseline requires matching tokens and trees for seventeen fixtures
and both complete stdin drivers (`driver.crk` and `parser-driver.crk`).
Three exercise scalar functions with no module header, a simple header and
a dotted header with leading trivia. The others cover project selections,
bundled imports and aliases, private and public scalar records, nested
`if`, `else if` and `while` statements, error declarations with messages
and includes, and chained field, index and slice expressions. The corpus
also tests typed error returns with `using IO`, qualified generic record
fields, exported functions with `ref` parameters, mutable locals with
assignments, borrowed and mutable slices, and `try` on qualified calls
with explicit `mut` arguments. The last three fixtures cover scalar casts
and bitwise operators, collection and range loops, and literal matches with
grouped patterns and inclusive ranges. The parser does not resolve imports
or names. Matching a driver checks its syntax without compiling it in Crank.

The lexer and parser sources must have matching tokens and parse in Python
without diagnostics. The bounded parser still reports E900 on both full files.
The baseline checks the first occurrence of the specified token sequence
inside the blocked declaration. For `Node {`, the diagnostic must point
at the constructor name, skipping the earlier `Node` type argument. It also reruns the parser on the original bytes
up to that declaration and compares the resulting tree with Python.

| Prototype | Checked prefix after module and imports | Blocked declaration | E900 token sequence |
| --- | --- | --- | --- |
| `lexer.crk` | 15 declarations through `valid_byte` | `lex` | `fail` |
| `parser.crk` | 18 declarations through `scalar_code` | `append_node` | `Node {` |

Python supplies the declaration starts, including visibility modifiers.
The separate `prefix` result includes the byte length, count of complete
declarations including headers, and parser comparison.
`prefix.verified_after_imports` counts only complete declarations after the
imports when the prefix AST matches. It is zero on a prefix failure.
Full driver matches count once per file. Prefix matches
never increase the full-file match count. A change to the expected gap
or a prefix mismatch fails the baseline. The workflow logs both results
and saves the report on failure.

For an exploratory run, replace `--baseline` with individual files or
directories such as `core` to scan all nested
`.crk` files. Use the same relative paths for comparisons. The corpus SHA-256
covers sorted pairs of path and raw file SHA-256, including exclusions.
Record the compiler revision separately. Counts are per file and per stage.

- Lexer `match` requires all lossless token kinds, offsets and line/column
  positions, including trivia and EOF. Lexer diagnostics have no independent
  driver protocol.
- Parser `match` compares the same canonical source-backed scalar tree used by
  the differential tests. `diagnostic_match` compares the first error code
  and span, including the worker token index against the Python token stream.
  This measures syntax only.
- `unsupported` records the first E900 token (up to 48 characters), its span
  and any Python error. `declaration_index` is the zero-based top-level
  source declaration at that token, or null when no declaration starts
  there. `header_imports` counts consecutive imports after a leading module.
  `unsupported_tokens` counts first gaps across files.
  E003 and E004 count separately as depth and storage/list limits.
  The report includes a named type nesting limit of 24 levels and a limit
  of 256 arguments per type application. Input over 1 MiB or containing
  non-ASCII bytes is counted and skipped before dispatch.
- Exit 1 indicates a mismatch, a failed driver (including the 30-second
  per-call timeout), a comparison failure or a nonempty `baseline_errors`
  list. In exploratory runs, exclusions and limits alone leave the exit
  status at zero. Check the counts before claiming coverage.
  Invalid paths and empty corpora produce a usage error.

Run `python3 -m unittest tests.test_selfhost_inventory` for focused checks
of the report and protocol handling without invoking either executable.
