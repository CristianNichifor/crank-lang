# Formatter (`crank fmt`)

Slice 1 of [the tooling design](../design/tooling-design.md) section 6: one layout,
no options, printed from the lossless token stream of `frontend.lex`.
Implementation: `crank_lang/tooling/source_formatter.py`.

```sh
./crank fmt a.crk b.crk        # rewrite in place
./crank fmt --check a.crk      # change nothing; exit 1 if a file differs
./crank fmt --check --skip-invalid a.crk   # leave unparsable fixtures alone
```

## Layout

The formatter only rewrites whitespace between tokens:

- every source line is kept; the parser reads some line breaks (`return`
  followed by a newline), so lines are never joined or split;
- indentation is four spaces per open `{`, `(` or `[`; a line starting
  with closers is dedented by them;
- runs of spaces and tabs collapse to one, trailing whitespace goes, also at the
  end of a `//` comment; a `///` line keeps it, since it can be input of an
  example or a line break in Markdown;
- one space after `,` and `:` (none before a closer), around `->`, `=`,
  `+=`, `-=`, `*=`, `/=`, `==`, `!=`, and before `{`; none after an
  opener or before a closer, `,`, `:` or `;` unless the source had one;
- one space around every binary operator (`a + b`, `x << 1`, `a < b`);
  also in the value of a constant and in an array length (`[N + 1]u8`);
  the operator roles come from the parser's syntax tree, so unary `-` and
  `!` are told apart and lose any space after them (`-x`, `!ok`), except
  before another operator, where the space keeps the two tokens apart;
- a closure literal without captures is `fn (a, b) { ... }`, with a space, and
  a function type `fn(i32)` keeps none;
- a trailing comment is separated by one space;
- blank lines collapse to at most one; none at the start or end; the file
  ends with one newline.

A file with a lexical or parse error is left unchanged and its first
diagnostic is printed; `fmt` then exits 1.

## Contract

`tests/test_formatter.py` checks, for every tracked `.crk` file that parses
(402 of 412; the rest are syntax-rejection fixtures):

1. the token stream without whitespace, and without blanks at the end of `//`
   comments, is identical before and after;
2. `fmt(fmt(s)) == fmt(s)`;
3. the lowered `ProgramIR.dump` is identical once source positions (line,
   column, start, end) are removed, or both sides give the same diagnostic
   codes. Positions necessarily move when whitespace changes.

The repository's `.crk` files are formatted; `.github/workflows/format.yml`
runs `fmt --check --skip-invalid` over every tracked one.

## Not yet

- Breaking one-line blocks (`fn f() { return 1 }`) onto separate lines, as
  in the plan's example, and line-length wrapping.
- Multi-module IR comparison: `compile_source` rejects imports (E203), so
  files with imports are compared by tokens and diagnostics only.
