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
program. Start with a supported fixture and the actual prototype sources.

```sh
python3 -m tools.checks.selfhost_inventory \
  --lexer out/selfhost-lexer/program --parser out/selfhost-parser/program \
  tests/fixtures/selfhost-parser-input.crk selfhost
```

Pass individual files or directories such as `core` to scan all nested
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
  and any Python error. Group these tokens to prioritize missing constructs.
  E003 and E004 count separately as depth and storage/list limits. Input over
  1 MiB or containing non-ASCII bytes is counted and skipped before dispatch.
- Exit 1 indicates a mismatch, a failed driver (including the 30-second
  per-call timeout) or a comparison failure. Exclusions and limits alone
  leave the exit status at zero. Check the counts before claiming coverage.
  Invalid paths and empty corpora produce a usage error.

Run `python3 -m unittest tests.test_selfhost_inventory` for focused checks
of the report and protocol handling without invoking either executable.
