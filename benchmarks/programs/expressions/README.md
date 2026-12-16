# Integer expression evaluator

Read expressions from stdin, evaluate every nonblank line, and write the number
of expressions and their signed sum as `COUNT SUM\n`. The two fields use
decimal notation and one ASCII space. Success exits with status 0. Any syntax,
range, size, depth, or input-read error writes only `error\n` to stdout and
exits with status 1. No partial summary is emitted.

[The sample](sample.txt) produces `4 20\n`. Empty or all-blank input produces
`0 0\n`.

## Grammar and limits

LF separates expressions. A final LF is optional. Space, horizontal tab, and
carriage return may appear between tokens, including before or after an
expression. Whitespace cannot split a decimal token or continue an expression
across a line. All other bytes outside the grammar are invalid.

```text
expression = product { ("+" | "-") product }
product    = factor { "*" factor }
factor     = "-" factor | "(" expression ")" | decimal
decimal    = digit { digit }
digit      = "0" ... "9"
```

- Binary operators associate to the left. Unary minus binds before multiplication.
- Decimal literals are in `0..2147483647`. Leading zeroes are allowed.
  The minus sign is an operator, so `-2147483648` is invalid, but
  `(-2147483647-1)` evaluates to the signed 32-bit minimum.
- Every operator result and the running sum after each line must fit signed
  32-bit range. Overflow fails immediately, even when a later operation
  could bring the value back into range.
- Input is at most 1,048,576 bytes, including whitespace. The parser allows
  up to 32 simultaneously nested unary minuses and parentheses combined.

All five sources scan bytes once with a cursor. Each parenthesis level keeps a
pending product and a running additive total. Unary chains and binary operators
use loops. Only parentheses recurse. Arithmetic widens to signed 64 bits before
checking and narrowing to signed 32 bits. Parsing takes linear time and at most
33 expression frames. Each program reads stdin before parsing. Unified uses
`io.read_all(mut heap)`, whose runtime ceiling is 64 MiB, then enforces the 1 MiB
workload limit. The standalone ports stop reading after 1 MiB plus one byte.

## Run

From the repository root:

```sh
./crank run examples/expression-evaluator.crk < benchmarks/programs/expressions/sample.txt
```

For large inputs under the interpreter, raise the CLI instruction budget with
`--steps`. The compiled backends have no interpreter instruction budget.

From this directory, build any of the standalone ports:

```sh
clang -std=c11 -O3 main.c -o /tmp/expr-c
rustc --edition=2021 -C opt-level=3 -C overflow-checks=yes main.rs -o /tmp/expr-rust
go build -trimpath -o /tmp/expr-go main.go
zig build-exe main.zig -O ReleaseSafe -lc -femit-bin=/tmp/expr-zig
```

The Zig port uses libc for stdin/stdout and Zig for parsing and arithmetic.
