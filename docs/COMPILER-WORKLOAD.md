# Small compiler-style workload

`examples/compiler-workload/main.uni` runs a bounded, multi-module source
processing pipeline using existing language features and core libraries. It is
an integration workload, not a production compiler, benchmark, or evidence that
an arbitrary large application compiles.

The implemented grammar is:

```text
program = { "let" name "=" expression ";" }
expression = term { "+" term }
term = atom { "*" atom }
atom = integer | name
name = [a-z][a-z0-9_]*, excluding "let"
integer = [0-9]+
```

Whitespace is space, tab, LF, or CR. Multiplication has higher precedence than
addition; both associate left. There are no parentheses, unary operators,
comments, strings, types, functions, or nested scopes. Empty input is valid.
Tokens do not require separating whitespace where their boundaries are already
unambiguous. After the source-size bound, input passes strict UTF-8 validation;
valid non-ASCII text is
then rejected as unsupported syntax. Names use byte equality, with no Unicode
normalization or locale rules.

All literals and intermediate values must be in `0..2147483647`. Literal
accumulation, addition, and multiplication check their limits before arithmetic;
violations return a diagnostic status rather than trapping or wrapping. Values
are stored as `u32`, while the bounded digest uses `u64`. This also avoids the
Clang Wasm link failure (`undefined symbol: __multi3`) once observed for checked
variable `u64` multiplication: optimized Clang lowered the overflow test to a
128-bit multiply that needs compiler-rt's `__multi3`. The backend now defines
`__multi3` locally when a checked 64-bit multiply is emitted
(`tests/test_checked_mul64_differential.py`). Declarations become visible after their initializer evaluates;
duplicates, unknown names, forward references, and self references fail.

The separate imported modules implement these stages:

- `lexer.uni` owns a `List(Token)`; each token owns validated `Text` spelling,
  including punctuation. Sources larger than 65,536 bytes are rejected.
- `parser.uni` borrows the token slice and builds postorder `List(Node)` storage.
  Nodes contain scalar child indexes and independently owned `Text` names;
  empty names are also valid owners. There are no recursive storage types.
- `evaluator.uni` borrows the AST, stores scalar results by node index, and owns
  a `Map(u32)` of symbol names and values. References use `get_ref` to borrow
  values; declaration insertion copies the name into the map's owned key.
- `main.uni` sequences the stages. `parse_owned` consumes tokens and returns
  the AST, so token storage is destroyed before evaluation begins. The AST
  therefore cannot depend on token spelling storage.

Owners use the default heap. There is no arena claim. The parser and evaluator
hold read-only views while their respective output containers mutate. Parsing
and evaluation still allocate; this is not an allocation-free read benchmark.
Flat storage avoids recursion and handles long expression chains, but no claim
is made about general parser recovery or unbounded inputs.

The deterministic return protocol is `1` for lexical/UTF-8/source-bound errors,
`2` for syntax errors, `3` for symbol/arithmetic errors, and `digest + 4` for
success. Allocation errors are caught at their current pipeline stage. Errors
stop the pipeline; there are no source locations or multiple-error recovery.
The digest starts at 17 and, for each successful declaration in order, folds its
value and each ASCII name byte with `(digest * 131 + item) % 2147483647`.
Empty input returns 21. `fixture(which)` runs fixed valid and invalid sources;
`verify(count)` generates a chain of at most 512 declarations. Larger counts
return 1. `stress(which)` covers exactly 65,536 and 65,537 source bytes (spaces),
a literal with 8,192 leading zeroes, and a single expression containing 512 terms.
These use the same pipeline and run only on compiled engines in the focused
suite. Every exported wrapper asserts `live_allocations() == 0` after all
pipeline/input owners leave scope, on success and failure.

Run the focused checks from the repository root:

```sh
python -m unittest discover -s tests -p test_compiler_workload.py -v
```

The Python oracle independently validates complete statements with regular
expressions, splits sums/products, and evaluates with Python integers and a
symbol dictionary; it does not call the language parser or compiler. Fixtures
cover syntax errors both before and after prior work, duplicate definitions,
unknown/self/forward references, literal and arithmetic overflow before
a later zero factor, both zero multiplication operand positions, the maximum
integer, identifier and whitespace boundaries, unsupported syntax, valid
non-ASCII and malformed UTF-8. The oracle strips leading zeroes before bounded
decimal conversion so Python's decimal digit limit cannot reject valid input.
Interpreter smoke uses generated sizes 0, 1, and 4 under a two-million-step budget. Native C, Direct Wasm, and
Clang Wasm also run sizes 16, 128, and 512 and the count-bound failure. Native
ASan/UBSan/LSan covers every fixture, all four stress inputs, and representative
generated sizes with `detect_leaks=1`. The sanitizer test explicitly skips when
tracing is visible or the LSan runtime reports its specific ptrace fatal error;
a skip means leak detection was not verified. An untraced run is required for
LSan evidence. Explicit live allocation assertions remain active across the
other engines regardless of tracing. This suite does not modify conformance
coverage or run the full project gate.
