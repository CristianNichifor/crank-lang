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
all `.crk` files under `selfhost/`, including three prototypes and their
stdin drivers, twenty-two syntax fixtures and every top-level
`examples/*.crk` file. The workflow compares this directory with
`TOP_LEVEL_EXAMPLES` before building. Keep that list sorted when adding,
renaming or removing an example. The table highlights some of the syntax
covered by these programs.

| Programs | Syntax checked |
| --- | --- |
| `direct-scalar.crk`, `direct-capabilities.crk` | Exported C functions, contexts and test blocks |
| `direct-errors.crk` | Typed errors, lazy fallbacks and UTF-8 literals with embedded NUL |
| `direct-aggregates.crk`, `direct-ownership.crk` | Payload patterns, derived equality, deferred calls and fallback expressions |
| `buffers.crk` | Buffer parameters, fallible buffer results and transfers |
| `comptime.crk` | Integer parameters, array length expressions and numeric constraints |
| `function-values.crk` | Function types in fields, parameters, results and locals |
| `generic-data.crk` | Generic declarations, nested applications, borrowed and consuming matches |
| `fallible-views.crk` | Slice results, fallible calls and error propagation |
| `utf8-echo.crk` | Error inclusions, imported aliases and IO contexts |
| `owning-buffer.crk` | Buffer fields and ownership transfers |
| `errors.crk` | Error propagation and recovery with deferred cleanup |
| `generic-functions.crk` | Explicit and inferred type arguments with applied records |
| `closures.crk`, `closures-values.crk` | Nested closures, explicit captures and fallible callbacks |
| `closures-escaping.crk` and its eight `closures-escaping-*.crk` examples | Owned function types, captured buffers, views and stored callbacks |
| `config-location.crk`, `error-context.crk` | Captured error details, early returns and fixed array repetition |
| `json-lines.crk`, `json-lines-stream.crk` | Handler blocks on bindings and calls, streaming callbacks |
| `owning-rows.crk`, `storage-collections.crk` | Nested enum payloads, record arrays and collection calls |
| `owning-key-policies.crk` | Explicit hash and equality functions for owned keys |
| `freestanding-kernel.crk` | Exported checksum and wrapping arithmetic |
| `kernel-allocator-hook.crk`, `kernel-arena-reuse.crk`, `kernel-mmio-register.crk` | Unsafe blocks in exported device and storage routines |

The same checks cover `core/key_error.crk`, `core/fixed_buffers.crk`,
`core/option.crk` and `core/search.crk`. The last combines a qualified
trait bound with a callback that borrows its argument. The pass case
`tests/pass/generic-data-bounds.crk` exercises multiple bounds on generic
records, enums and functions.

`core/number.crk` covers marker traits and implementations.
`core/io_source.crk` and `core/io_sink.crk` exercise method signatures and
implementations for local and qualified types. `core/watch.crk` combines
callback types with fallible operations. The pass cases `trait-call-on-ref`,
`traits-concrete-associated` and `catch-owned-values` check trait calls,
associated type projections and early exits from handlers.
`tests/pass/task-error-void.crk` covers bound catch expressions.
`tests/pass/const-alias.crk` combines scalar aliases with an array alias
whose length comes from a named constant. `core/sync.crk` uses error
unions as function parameters alongside type aliases and generic channels.

Eight pass cases cover literal and byte handling in complete programs.
`text-str-bytes`, `str-bytes-view`, `byte-escapes` and `string-literal-bytes`
combine raw Unicode, escapes and byte views. `path`, `grapheme`, `unicode`
and `config-detail` use these literals in paths, text processing and errors.

The distinct type checks cover `core/path.crk`, both files in
`tests/pass/distinct-types/`, `distinct-generic` and `new-value-before-mut`.
The two field alignment cases cover ordinary and C records, nested layouts
and arrays. The inventory compares the declarations without computing
native offsets or executing unsafe blocks. The pass cases `key-policy`,
`key-policy-qualified`, `map-set-owning` and `module-errors` check key
policies with local and qualified functions. `tests/pass/checker-tagged-ids.crk`
combines distinct tags, public type aliases, record constants and derived
equality on a generic record.

### Compiler applications

The baseline checks all four files in `examples/compiler-workload/`,
including the long conditional chain in `main.crk`. It also checks all
22 sources in `applications/type_checker/`, from the lexer and syntax tree
through type inference and diagnostic reporting. Each file must match
independently. The drivers do not execute either application.

Before building, the workflow compares both directory trees with
`COMPILER_WORKLOAD` and `TYPE_CHECKER`. Update the sorted lists when adding,
renaming or removing a source in either directory.

### Explicit imports

The nine prototype and driver files import seven bundled modules directly.
Their imports reach eleven additional modules. The baseline pins each file
once, even when several modules import it. The lexer and parser compare each file
independently against Python.

| Import path | Files |
| --- | --- |
| Direct | `core/host.crk`, `core/io.crk`, `core/json.crk`, `core/map.crk`, `core/mem.crk`, `core/owned_list.crk`, `core/utf8.crk` |
| Indirect, under `base/` | `cleanup.crk`, `iter.crk`, `task.crk` |
| Indirect, under `core/` | `file_read.crk`, `format_digits.crk`, `index_error.crk`, `key_error.crk`, `missing_key_error.crk`, `option.crk`, `room_error.crk`, `text.crk` |

Before building, the workflow walks explicit imports with the Python
frontend's native resolver. This resolves aliases and maps `base:mem` to
`core/mem.crk`. A changed import graph that adds, removes or moves a file
between these groups requires updating `DIRECT_IMPORTS` or `INDIRECT_IMPORTS`
and checking the workflow path filters. The check excludes implicit
compiler dependencies and the dependencies of unrelated example programs.

The inventory sends UTF-8 comments and string literals unchanged.
A closed invalid byte literal such as `'é'` also reaches both drivers so
exploratory runs can compare its E001 diagnostic. All token and diagnostic spans use
zero-based UTF-8 byte offsets with an exclusive end. Lines and columns
start at one. Columns count Unicode scalar values, so a four-byte character
in a comment or string advances the column by one.

### How to interpret coverage

A missing required file, an excluded input, a limit reached or a matching
diagnostic fails this gate. No prefix check can count as a complete file.

This is a syntax check. The bounded frontend reads its own source as
input. Python still builds the drivers and handles name resolution, type
checking and code generation.

The fixtures exercise module and import lines, records, error declarations,
typed returns, scalar and slice parameters, mutable bindings, calls, loops,
casts, operators, control flow, literal patterns, `fail`, nested records,
destructuring, block-form `catch`, fixed arrays including empty arrays,
enum payloads, variant patterns and derived equality.
The inventory parses test blocks without executing them.

On a full parser match, `verified_after_imports` counts top-level source
declarations excluding modules and imports. `nodes` and `edges` count records
in the driver's flat tree. The tool verifies both counts against the emitted
records and checks each against its limit of 65,536. The workflow logs these
counts for each prototype and example and saves the report even on failure.

## Parser diagnostics

Use the same prebuilt drivers to check the 111 pinned malformed sources
in `tests/reject/`. They cover 33 first diagnostic codes.

```sh
python3 -m tools.checks.selfhost_diagnostics \
  --lexer out/selfhost-lexer/program --parser out/selfhost-parser/program
```

Every case must match the full token stream and Python’s first parser
diagnostic code, byte range, line and scalar column. Acceptance, unsupported
syntax and resource limits all fail this check. CI saves the results in
`selfhost-diagnostics.json`.

Append `--survey` to include every top-level rejection fixture that Python
rejects during parsing. The command exits unsuccessfully on any mismatch
in that expanded set. CI requires parity on all pinned cases. It reports
additional parser rejections separately in `selfhost-survey.json` so
new mismatches can be investigated before pinning them. This survey is
informational in CI. Its file list and counts are empty when every Python
parser rejection has a pin. Files that fail only in type checking or
lowering are outside the survey.

## Bounded semantic comparisons

[Hosted run #591](https://github.com/CristianNichifor/crank-lang/actions/runs/53246212515)
matched all 174 complete sources at both syntax stages and all 111
parser diagnostics. The v7 semantic checks matched 53 programs and 74
first diagnostics. All 20 unsupported controls were explicitly declined.

The hosted workflow now checks 178 fixtures against Python and saves
`selfhost-semantics.json` alongside the syntax reports. Reproduce the
comparison with the checker driver and the Python frontend from the same
revision.

```sh
./crank build selfhost/checker-driver.crk --target native -o out/selfhost-checker
python3 -m tools.checks.selfhost_semantics --checker out/selfhost-checker/program
```

The [Crank checker](../../selfhost/checker.crk) collects function signatures
from the flat tree before checking any function body.
It resolves a `let` or `mut` initializer before introducing the name.
The subset covers plain functions with `i32`, `bool` or fixed arrays of either type
as parameters and results, local bindings, assignments, conditionals, `while` loops,
direct calls and returns.

Calls resolve against plain functions declared in the same source file.
Forward calls, recursion and mutual recursion all use the same signature
lookup. A call never triggers another check of its target's body.
A local scalar can shadow a function but cannot be called. E101 points
to the opening parenthesis for an unknown or shadowed target. E108
at the same position reports a wrong argument count before checking
argument types. For a wrong argument type, E103 points to the root token
of that argument. Qualified calls, intrinsics and function values remain
outside the subset.

The parameter list, function body and each branch have separate scopes.
An initializer can read the outer name before shadowing it. A duplicate
in the same scope gives E104. A branch-local binding disappears on exit
and is invisible to its sibling. Each `if` condition must be boolean.
An `else if` chain reuses the enclosing scope for each condition.

An assignment resolves its target in the innermost matching scope.
A write to a parameter or a `let` binding gives E110 at that name before
the right-hand side is checked. A mutable local accepts `=` with a value
of the same type. Integer locals also accept `+=`, `-=`, `*=`, `/=` and `%=`.
The checker reports E103 for an incompatible value or a boolean compound
assignment.

The checker accepts fixed arrays with a decimal length from 0 to 65,536
and `i32` or `bool` elements, subject to the parser's existing limits.
A binding can infer its array type or specify it explicitly. An element
list such as `[2]i32 { 3, 5 }` checks each element against the declared
type. A repeat such as `[3]bool { repeat ready }` records the expression
once, even when Python expands multiple copies. A zero-length repeat
has no evaluated operand. The checker reports E181 when the length
times the number of values written in the operand exceeds 8,192.
An ordinary function call in a nonempty repeat gives E103.

A new binding such as `mut closing = opening` copies the named array.
It resolves the source before introducing the destination, including
when a local shadows another array with the same name. An explicit
annotation must match both the length and the element type.

A mutable array accepts a new whole value from a literal, a named array
or a direct call. Functions can accept and return these same values.
Each argument, return and replacement must match both the element type
and the length, even for empty arrays. An array parameter is immutable.
The [forward call fixture](../../tests/fixtures/selfhost-semantic-array-forward.crk)
passes a copy through another function and updates the result.

Indexing uses a named local array or parameter and an `i32`
expression. Wider standalone index literals return `UNSUPPORTED`.
A negation or complement around a failing expression preserves the
inner diagnostic. For example, `a[-(1 / 0)]` reports E382 at `/`. An
indexed write requires a mutable array and a matching element type.
An integer element also accepts `+=`, `-=`, `*=`, `/=` and `%=`.
The comparison checks the declared length even when the index is dynamic.
Bounds are enforced at runtime. A well-typed read at `-1` or write at the
array length can still trap with R004.

Every path must return a value of the declared type or diverge. An `if`
checks both arms even for a literal `true` condition. A `while` needs a
boolean condition and introduces a new scope for its body. The loop can
run zero times unless the condition is literal `true`. Only a reachable
`break` targeting that loop allows a `while true` to fall through.
A `continue` transfers control to the nearest loop condition. An inner
loop consumes its own jumps. Statements after a return, jump or endless
loop still undergo checking.

Expressions can use names, decimal literals, booleans, parentheses and
scalar calls. Unary `!` requires a boolean. Negation `-` and complement
`~` require an integer. The comparison preserves the original operand of
`~` even when Python rewrites it to an exclusive-or expression. Binary
operators follow these rules.

| Operands | Operators | Result |
| --- | --- | --- |
| `i32` | `+`, `-`, `*`, `/`, `%` | `i32` |
| `i32` | `<`, `<=`, `>`, `>=` | `bool` |
| Two of the same scalar type | `==`, `!=` | `bool` |
| `bool` | `and`, `or` | `bool` |

The [comparison tool](../../tools/checks/selfhost_semantics.py)
observes resolved declarations and types through Python's index callbacks
and checked syntax tree. Neither checker executes the fixture. The checker
reports E382 for a trapping operation on constant integer operands. For
example, `1 / 0` is a constant error, while `x / 0` with an `i32` parameter
is type checked without evaluating it. The comparison does not certify
runtime behavior.

The checker driver reads one source file on stdin. All spans are zero-based,
half-open UTF-8 byte ranges. Successful output starts with
`OK use_count expression_count flow_count signature_count call_count mutable_count assignment_count jump_count array_count index_count`,
followed by the rows below. The JSON report uses format
`crank.selfhost.semantics.v9`.

| Row | Fields |
| --- | --- |
| Name use | `use_start use_end declaration_start declaration_end type` |
| Literal | `start end type` |
| Unary expression | `operator_start operator_end operand_start operand_end type` |
| Binary expression | `operator_start operator_end left_start left_end right_start right_end type` |
| Condition or return | `kind keyword_start keyword_end expression_start expression_end type` |
| Signature | `name_start name_end result_type parameter_count [result_length]` |
| Parameter | `name_start name_end type [length]` |
| Call | `open_start open_end callee_start callee_end declaration_start declaration_end result_type argument_count` |
| Argument | `root_start root_end type` |
| Mutable declaration | `mut name_start name_end initializer_start initializer_end type` |
| Assignment | `assignment operator_start operator_end target_start target_end declaration_start declaration_end rhs_start rhs_end type` |
| Jump | `kind keyword_start keyword_end while_start while_end` |
| Array value | `kind site_start site_end initializer_start initializer_end element_type length form` followed by `source_start source_end` for copies |
| Index read | `read open_start open_end name_start name_end declaration_start declaration_end index_start index_end element_type length` |
| Index write | `write open_start open_end name_start name_end declaration_start declaration_end index_start index_end element_type length assignment_start assignment_end value_start value_end` |

Name uses come first. Literal and operator rows follow in postorder.
The operand spans identify the immediate child tokens. In `x + y * z`
the right operand of `+` points to `*`, so a different grouping fails
even when every type matches. Flow rows follow in source order. Each
records `if`, `while` or `return`, the keyword span, the root token of the condition
or returned expression, and its type.

Signatures appear in declaration order. An array parameter or result
uses its element type and appends its length to the row. Zero denotes an
empty array. A scalar has no length field. Other rows use `array` for a
whole-array type and a separate array value row supplies its shape.
Calls appear in postorder.
Each signature is immediately followed by its parameter rows and each
call by its argument rows. For example, `pick(f(x), g(y))` reports
`f`, then `g`, then `pick`. The two argument rows for `pick` point to
the opening parentheses of `f(x)` and `g(y)`.

Mutable declarations and assignments follow as two separate groups,
each in source order. The initializer and right-hand side spans point
to their expression root tokens. Each assignment identifies both the
target name and the declaration it updates. A scalar target also appears
once in the name uses before any uses on the right-hand side. Jump rows
follow in source order. Each records `break` or `continue` and the
span of its target `while` keyword.

Array values follow in expression order. The site identifies a binding
name (`let` or `mut`), operator (`assign`), opening call parenthesis
(`argument`) or keyword (`return`). The form is `list`, `repeat`, `call`
or `copy`. A copy records the source name as its initializer
and the declaration of that name in its final two fields. Index rows carry the
opening bracket span, the array name and its declaration, the index
expression root, the element type and the array length. A write also
identifies the assignment operator and the value root. A compound
operator has one write row covering the full operator token. An explicit
read on the right produces its own read row. Whole-array assignment also has an assignment
row resolving the target. An array binding or use has no scalar mutable
or name use row. Scalar expressions inside the initializer,
index and assigned value still appear in the earlier groups. The
comparison requires all counts and all facts in order.

A failure returns a single `ERR code start end` or
`UNSUPPORTED start end` line. The driver never reports partial facts.
Unrecognized constructs, syntax errors and expression nesting reaching
24 levels from a zero-based root return `UNSUPPORTED`.

| Expected outcome | Files | Required evidence |
| --- | ---: | --- |
| Match | 71 | Types, bindings, literals, operands, conditions, returns, signatures, calls, assignments, jump targets and indexed accesses |
| E101 | 12 | First unresolved name or call target and exact byte span |
| E103 | 45 | First type mismatch, missing return value or out-of-range literal and exact span |
| E104 | 4 | Duplicate parameter or local binding at the second name |
| E105 | 6 | Missing return path at the function keyword |
| E106 | 2 | Jump outside a loop at the keyword |
| E108 | 3 | Too few or too many arguments at the opening parenthesis |
| E110 | 5 | Immutable assignment target at the name or opening bracket |
| E130 | 2 | Use of the built-in type `IO` as a value |
| E140 | 2 | Use of `context` without a bound capability |
| E181 | 1 | Repeat exceeds the written-value limit at its opening bracket |
| E382 | 7 | Overflow or division by zero at the same operator |
| Unsupported | 18 | Python accepts the program and Crank identifies a source token outside its supported subset |

The unsupported controls cover binary bitwise operations, indirect and intrinsic
calls, unsigned functions, nested arrays, mutable array parameters,
bitwise indexed updates, labels, `for` loops and
programs outside the scalar declaration subset. If the Python program cannot be represented
by the protocol, the report marks it with `outside_protocol`. An empty
success response cannot stand in for a valid record, enum, test, extern
function or trait. Only explicitly pinned unsupported cases pass this
last check. They count separately from semantic matches. Keep the fixture set in
`tools/checks/selfhost_semantic_cases.py` synchronized with
`tests/fixtures/selfhost-semantic-*.crk`.

The [standalone route planner](../../tests/fixtures/selfhost-semantic-route-plan.crk)
uses nested loops to find the earliest arrival across three routes.
The comparison checks all five calls and four jump targets. A separate
runtime test executes only this fixture and checks every departure cutoff
from -1 to 60 against an independently enumerated timetable.

```sh
./crank run tests/fixtures/selfhost-semantic-route-plan.crk --backend interpreter
python3 -m unittest tests.test_selfhost_route_plan
```

The [inventory program](../../tests/fixtures/selfhost-semantic-inventory-bin.crk)
fills orders in shelf order and skips one bin until inspection. A separate
test compares the remaining stock with a per-unit manifest for 348 inputs.
Two boundary tests check that a negative index on a read and an index
equal to the length on a write still trap in the interpreter.

```sh
./crank run tests/fixtures/selfhost-semantic-inventory-bin.crk --backend interpreter
python3 -m unittest tests.test_selfhost_inventory_bin
```

The [stock audit](../../tests/fixtures/selfhost-semantic-stock-audit.crk)
initializes four shelves with the same count, copies the opening stock
and applies both sides of a transfer to the copy. The interpreter test
compares net movement with a direct calculation over 960 combinations
of source, destination, amount and queried shelf. It includes transfers
to the same shelf, negative requests and requests above the opening balance.

```sh
./crank run tests/fixtures/selfhost-semantic-stock-audit.crk --backend interpreter
python3 -m unittest tests.test_selfhost_inventory_bin
```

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
  of 256 type parameters or arguments per declaration or application.
  Computed array lengths allow up to 128 arithmetic nodes and 32 symbol
  occurrences. A declaration allows up to 32 constraints, with up to 32
  traits per bound. Closure literals allow up to 256 captures and 256
  parameters. Traits allow up to 32 supertraits and 256 body items.
  Before dispatch the inventory skips sources over 1 MiB (`source_limit`),
  malformed UTF-8 (`invalid_utf8`) and non-ASCII characters in prefixed
  number tokens such as `0x٣` (`non_ascii`). Non-ASCII digits outside
  those tokens reach both drivers for comparison of the E001 byte range.
- Exit 1 indicates a mismatch, a failed driver (including the 30-second
  per-call timeout), a comparison failure or a nonempty `baseline_errors`
  list. In exploratory runs, exclusions and limits alone leave the exit
  status at zero. Check the counts before claiming coverage.
  Invalid paths and empty corpora produce a usage error.

Run `python3 -m unittest tests.test_selfhost_inventory` for focused checks
of the report and protocol handling without invoking either executable.


## Cross-file call resolution

The [project driver](../../selfhost/project-driver.crk) reads the entry
first, followed by its dependencies in any order. Each frame has a module
stem, one space, a decimal byte length, LF and exactly that many source
bytes. No filesystem lookup is involved. The driver accepts selected
imports and a subset of unary i32 functions with direct calls.
A call and its declaration each carry their own file number and half-open
byte range. Two files can declare the same private name at the same offset.

The [comparison](../../tests/test_selfhost_modules.py) checks six calls
against Python before and after renaming and reordering modules. Eight
diagnostic cases check both file and span. Incomplete frames, missing or
unreachable modules, cycles and unsupported signatures must produce no
partial call list. These results are separate from the single-file checker
totals. The project driver does not implement general module discovery
or lowering.
