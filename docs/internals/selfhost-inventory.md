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

## Hosted baseline

The baseline requires **complete token and syntax tree matches** for
`selfhost/lexer.crk`, `selfhost/parser.crk`, both stdin drivers, twenty-one
fixtures, `examples/direct-scalar.crk`, `examples/direct-capabilities.crk`
and `core/key_error.crk`. It also checks any new `.crk` files under `selfhost/`. A missing
required file, an excluded input, a limit reached or a matching diagnostic
fails this gate. No prefix check can count as a complete file.

This is a syntax check. The bounded frontend reads its own source as
input. Python still builds the drivers and handles name resolution, type
checking and code generation.

The fixtures exercise module and import lines, records, error declarations,
typed returns, scalar and slice parameters, mutable bindings, calls, loops,
casts, operators, control flow, literal patterns, `fail`, nested records,
destructuring, block-form `catch` and fixed arrays including empty arrays.
The examples also exercise compile-time type parameters, exported C functions,
contexts, deferred calls and test blocks. The inventory parses the test
blocks without executing them.

On a full parser match, `verified_after_imports` counts top-level source
declarations excluding modules and imports. `nodes` and `edges` count records
in the driver's flat tree. The tool verifies both counts against the emitted
records and checks each against its limit of 65,536. The workflow logs these
counts for each prototype and example and saves the report even on failure.

### Aggregate example

`examples/direct-aggregates.crk` must match the complete lexer stream.
The parser still reports E900 at `enum Choice`. The gate checks that exact
span against Python and requires a separate parser match on each original
byte range below. No declarations are synthesized to fill the gaps.

| First declaration | Stop before | Declarations excluding the module |
| --- | --- | ---: |
| `module demo.direct_aggregates` | `enum Choice` | 3 |
| `fn make_item` | `fn read_choice` | 7 |
| `export extern "C" fn choices` | first `impl Equal` | 10 |

These ranges leave out the payload enum, its variant match and three derived
equality implementations. Their results appear in `sections` with inclusive
start and exclusive end byte offsets. The whole file still counts once as
`unsupported`. A skipped section, a different first gap or a section mismatch
fails the gate.

## Exploratory runs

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
