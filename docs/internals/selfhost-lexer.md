# Self-hosted lexer slice

`selfhost/lexer.crk` is the bounded lexer implementation in Crank.
It implements a subset of the lossless token categories and matching order in
[`crank_lang/frontend/frontend.py`](../../crank_lang/frontend/frontend.py)'s `lex` function: horizontal whitespace,
comments, line feeds, numbers, quoted strings, identifiers, operators,
bad tokens, and EOF. It retains byte offsets and one-based
line/column numbers. Columns count Unicode scalar values. CRLF is represented as horizontal whitespace followed by
a newline, matching the Python frontend.

The Python frontend remains the oracle. Decimal and exponent spellings,
[byte literals](../../SPEC.md#grammar-outline) such as `'a'` and `'\xFF'`, and
prefixed integer candidates all have kind `number` (3). After `0x`, `0X`, `0b`
or `0B`, the lexer consumes every following ASCII letter, digit or underscore.
The Python parser checks the prefix and digits later, so `0b2` and `0x`
each remain one number token. A closed malformed byte literal such as `'ab'`
forms one `bad` token (7).

The lexer source limit is 1 MiB. The stdin example driver buffers the input
before it calls the lexer, so this limit does not bound the driver's initial
stdin allocation. The lexer accepts UTF-8 in line comments and
closed string literals. Inside quotes a backslash consumes one scalar.
A closed byte literal containing a non-ASCII scalar, such as `'é'`, forms
one `bad` token with the full literal span. An unclosed quote consumes
only the opener, so a later `//` can still start a comment.

The scanner uses `core:utf8.decode` to validate non-ASCII scalars.
Outside comments and quotes, a non-ASCII scalar forms one `bad` token
covering its full UTF-8 byte range and advancing the column by one.
For example, `1.५` gives a decimal number, a dot and a bad token for
the digit. The parser reports E001 on that token. Identifiers and
decimal numbers still use ASCII characters only.

Python includes Unicode word characters in a prefixed number such as
`0x٣`. The Crank lexer ends that candidate at the first non-ASCII
character. The inventory excludes these inputs from comparisons.
Malformed UTF-8 reports the starting byte of the invalid sequence through
`lex_at`. The parser uses that offset for E001. The 1 MiB limit is in
bytes and takes precedence over scanning.

Token values contain only kind and scalar span/position fields. The
caller keeps the input buffer alive and uses `[start..end]` to inspect spelling.
This slice does not claim full compiler or Unicode lexer parity. Malformed
ASCII input is still tokenized, including unclosed quotes (the quote is a
one-byte `bad` token, after which scanning continues).

Allocation and list-growth errors propagate through `!` results using `try`.
The list owns its token records; tokens contain no views or source allocation.
On an error, normal Crank ownership cleanup releases the partially built list
and the caller-owned input.

Run the token driver with `./crank run selfhost/driver.crk`; it reads
source from stdin and prints kind code, byte start/end, line, and column.
The focused oracle test compares the actual interpreter output to
`frontend.lex` on ASCII input, UTF-8 comments, quoted literals and invalid digits:

```sh
python3 -m unittest tests.test_selfhost_lexer -v
```
