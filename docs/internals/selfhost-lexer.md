# Self-hosted lexer slice

`selfhost/lexer.crk` is the first bounded ASCII lexer implementation in Crank.
It implements a subset of the lossless token categories and matching order in
[`crank_lang/frontend/frontend.py`](../../crank_lang/frontend/frontend.py)'s `lex` function: horizontal whitespace,
comments, line feeds, decimal/exponent numbers, quoted strings, identifiers,
operators, bad single bytes, and EOF. It retains byte offsets and one-based
line/column numbers. CRLF is represented as horizontal whitespace followed by
a newline, matching the Python frontend.

The [reference language](../../SPEC.md#grammar-outline) also accepts
hexadecimal and binary integers and single-quoted byte literals. This
slice splits prefixed integers after the leading zero and treats the
single quote as a bad byte. Compare spans and token kinds with the Python
frontend before expanding the accepted subset.

The lexer source limit is 1 MiB. The stdin example driver buffers the input
before it calls the lexer, so this limit does not bound the driver's initial
stdin allocation. The lexer validates the entire input as ASCII before
scanning, so non-ASCII bytes are rejected even inside comments, strings, or
escapes. Token values contain only kind and scalar span/position fields. The
caller keeps the input buffer alive and uses `[start..end]` to inspect spelling.
This slice does not claim full compiler or Unicode lexer parity. Malformed
ASCII input is still tokenized, including unclosed quotes (the quote is a
one-byte `bad` token, after which scanning continues).

Allocation and list-growth errors propagate through `!` results using `try`.
The list owns its token records; tokens contain no views or source allocation.
On an error, normal Crank ownership cleanup releases the partially built list
and the caller-owned input.

Run the token driver with `./crank run selfhost/driver.crk`; it reads
ASCII source from stdin and prints kind code, byte start/end, line, and column.
The focused oracle test compares the actual interpreter output to
`frontend.lex` on valid and malformed ASCII vectors:

```sh
python3 -m unittest tests.test_selfhost_lexer -v
```
