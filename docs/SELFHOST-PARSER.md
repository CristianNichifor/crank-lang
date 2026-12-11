# Bounded self-hosted parser

`selfhost/parser.uni` parses a limited scalar program subset using
`selfhost/lexer.uni`. It accepts `fn` declarations with typed scalar
parameters/returns, immutable `let` declarations, `return`, number and boolean
literals, names, named calls, parentheses, unary `-`/`!`, and arithmetic,
comparison, `and`, and `or` operators. Operator precedence follows
`frontend.Parser.PRECEDENCE` for the supported operators. Unsupported language
forms return E900 at the first unsupported construct (including unsupported type
constructors and compile-time parameters); malformed
supported syntax returns E002 at the frontend’s first error token. E001
marks bad or non-ASCII input, E003 marks expression recursion beyond 24 levels,
and E004 marks input, node, edge, parameter, or argument limits.

Input is limited to 1 MiB, AST storage to 65,536 nodes and 65,536 child edges,
and parameter/call argument lists to 256 items. The stdin driver reads the full
input before the parser applies its source limit. Raising `uni.py run --steps`
may be necessary for large inputs because interpreter fuel is a separate limit.
The parser stops at its first
error and does not implement the frontend parser's declaration/statement
recovery. This is a parser slice, not a complete compiler frontend.

The AST uses flat `List(Node)` and `List(usize)` arenas. Each node stores a
kind, source token indices, compact value/type codes, and a contiguous edge
range. Token indices refer to the lossless lexer result, so names, operators,
and literal spellings remain source-backed; the AST stores no source views.
The caller retains source for the token lifetime. Allocation failures propagate
as `!` errors; syntax errors return `ParseResult` records so the driver can
report their code and source span separately. Inside the parser every fallible
step is `try` at its line: `reject` records the code and token and fails, so the
first error unwinds straight to `parse`, which turns it into the `ParseResult`
and lets any other failure propagate. Partial arenas remain owned by
the result and are released when the caller leaves scope.

Node kind codes are program=1, function=2, parameter=3, binding=4, return=5,
number=6, boolean=7, name=8, call=9, unary=10, and binary=11. Type codes are
0 for no annotation, 1 through 10 for `i32`, `i64`, `u8`, `u32`, `u64`,
`usize`, `f32`, `f64`, `bool`, and `str`, and 11 for `void`. A function's
children are its parameters followed by body statements; its `value_code` is
the parameter count. Calls contain callee then arguments, binary expressions
contain left then right, and each other expression edge follows source AST
child order. `token_index` points to the source token for the node; for
functions it points to `fn`, while `aux_token_index` points to the function
name. Other nodes set both indices to their primary token.

Run the driver on source from stdin with
`python3 uni.py run selfhost/parser-driver.uni`. Run the focused differential
checks with `python3 -m unittest tests.test_selfhost_parser -v`.
