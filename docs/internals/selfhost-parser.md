# Bounded self-hosted parser

`selfhost/parser.crk` uses `selfhost/lexer.crk` to parse module and import
lines, error declarations, records and functions with scalar, named, slice, fixed array or function
results. Function bodies support `let` and `mut` bindings with inferred
or explicit scalar, named, slice, fixed array or function types, assignments,
`with` blocks, `return`, branches and loops.
Expressions include numeric, string and boolean literals,
names, closure literals, calls, field access, indexing, slices, parentheses, unary
`-`, `~` and `!`, casts, arithmetic, bitwise operations, comparisons, `and` and `or`. Operator precedence follows
`frontend.Parser.PRECEDENCE` for the supported operators. The
[driver type codes](../../tools/checks/selfhost_trees.py) cover all
fixed-width integers, `usize`, `f32`, `f64`, `bool`, `str` and `void` returns.

Like Python's `Parser.decl`, a `module` or `import` declaration takes every significant
token after the keyword on the same line. Its value joins their spellings,
so `module a . b // comment` gives `a.b`. Even an empty name, `module a..`
or repeated declarations produce nodes at this stage. A stray `.` on the
next line starts a new declaration and produces E002 at the dot. An invalid
character such as `@` still gives E001. Imports preserve project selections such as
`import shapes.{area, Point}` and aliases such as `import "core:host" as h`.
The parser also accepts incomplete imports such as `import a.{` on a line
by itself. It does no path validation, file loading or symbol resolution.

A `type` or `pub type` declaration accepts scalar and named fields.
For example, `pub type Item { private id: mut u16, ok: bool }` preserves
both field modifiers. A colon after `private` or `align` makes it a field
name. As in Python, each field may be followed by a comma and then a
semicolon, both optional. Fields use the shared node and edge limits.
An ordinary record accepts `private align(64) value: mut u64`.
An `extern "C" type` declaration accepts aligned fields without a
`private` modifier, or a semicolon for an opaque type. Alignment must be
a power of two from 1 through 4096. E350 (driver code 96) points to
the invalid literal or to the `align` keyword on a context field.
Named field types can be bare, qualified or applied to other types,
as in `Node`, `page.Entry`, `owned_list.List(Node)` or `Pair(Key, list.List(Value))`.
A field can borrow its value, as in `private source: ref Map(V)`.
The `ref` prefix is part of the type span (code 15), independent of
the field's `private` and `mut` flags. Each leading `ref` uses one level
of the type depth budget. A parameter instead stores its mode separately.
A type has at most one namespace qualifier. Type arguments start at
depth one. Reaching depth 24 gives E003, and a 257th argument in one
application gives E004. Both point to the first token of the excess type.
The constructors `Buffer`, `Slab` and `Id` take one element type. A local
binding with a storage annotation retains its full type span (code 15).
The parser recognizes `task.Cancel`, `task.Executor`, `task.Error`,
`time.Clock`, `time.Instant` and `time.Duration`. Unknown types in the
`task` or `time` namespace give E309 at the member (driver code 60).
Qualified `Vector` and specialized `int` types remain outside this subset.
The parser does no field type checking or layout.

A `keypolicy` declaration accepts a key type and exactly two operations,
`hash` and `equal`. Either can appear first and can name a function
in another module, as in `keypolicy K(text.Text) { equal: text.same, hash: h }`.
Omitting an operation gives E184 at the policy name. A duplicate or
unknown operation gives E184 at the member (driver code 101). The
compiler checks key storage and function signatures after resolution.

Node 230 points to the keyword and policy name, with the usual visibility
code. Its first child (231) spans the key type. The two remaining children
(232) span each operation name through the final identifier of its
function path in source order. The comparison groups the paths by name
because the frontend stores these as attributes on a type declaration.

Plain and public traits can be empty, as in `pub trait Integer {}`, or
declare associated types, required methods and default methods. A trait
can list up to 32 simple or qualified supertraits after a colon, separated
by `+`. The body accepts up to 256 items in source order. Each method
uses the function signature grammar. Duplicate methods and duplicate
trait names give E220. A trait listing itself as a supertrait gives E230
(driver code 45). These checks follow syntax diagnostics.

A standalone `impl Equal for Item from fields` can precede or follow its
local record, enum or key policy. C records and opaque types also qualify
at this stage. After parsing the declarations, the parser checks
that each target exists and is eligible for this syntax (E220) and that
it has only one equality implementation (E226). A malformed `from fields`
clause also gives E220. Equality derivation requires an unqualified
trait and target name. A concrete `Ordered` implementation can include
a trait qualifier, as in `impl sort.Ordered for Rank from fields`.
Node 255 records the `impl` token, the local target name and its index
in `value_code`. Comparison checks the full trait path and target without
traversing the compiler-generated ordering method.

Concrete implementation blocks accept a named trait and target with an
optional namespace on each, as in `impl io.Read for host.Stream { ... }`.
A marker implementation has an empty body. Node 130 points to `impl`
and the last token of the target, with the first target token in
`value_code`. Children are ordinary functions in source order. The
comparison uses the original method names before Python expands the
implementation. Local bindings support qualified annotations such as
`let value: Source.Item = extract(source)`.

A non-method item in an implementation gives E220. Duplicate methods
give E222 at the repeated method. Conflicting implementations give E226
at the second declaration, including conflicts with derived equality.

For an unqualified trait declared in the same source, an extra method
gives E222 at its `fn`. A missing required method gives E222 at `impl`.
A default method can be omitted. Membership checks precede signature
checks, independent of declaration order. E221 points to the implementation
method whose parameter count, modes, resolved types or `using` clause
disagree. Parameter names can differ.

The comparison recognizes scalars, local nominal types and concrete
`Self` targets. A bare associated type binds to the first recognized
type in each implementation. Aliases, applied types, wrapped results and
external names require further resolution. The reference compiler checks
these and resolves imported traits. Derived methods are checked separately.

Generic blocks such as `impl(comptime T: Type) Iterable for Buffer(T) {}`
accept up to 256 type parameters and 32 comma-separated trait bounds.
A target must apply one constructor to each declared parameter exactly
once. Parameter order may differ, as in `Pair(B, A)`. An invalid parameter
type, head or bound target gives E220. Duplicate implementations (E226)
are keyed by trait and target constructor, even when parameter names,
order or bounds differ. Generic equality can be derived with
`impl(comptime Tag: Type) Equal for Place(Tag) from fields`. The target
must be a local generic record or enum. A concrete derivation targeting
a generic declaration, or the reverse, gives E220. The parser preserves
parameter order and optional bounds. After parsing, the prototype checks
local field and variant payload
types against known equality implementations and reports E237 for a
missing implementation. Imported or unresolved names defer to the
reference compiler, which expands the method and checks conformance. Other
generic traits with `from fields` remain unsupported.

A generic implementation (151) uses the same token span and target index
as a concrete implementation. Its children are data parameters (95),
optional trait bounds (105) and method declarations in source order.
Generic derived equality (241) uses this same layout, ending after the
parameters and optional bounds. It has no generated method children.

Records and enums accept up to 256 explicit data parameters, as in
`type Box(comptime T: Type) { value: T }` and
`enum Choice(comptime T: Type) { Empty, Value(T) }`. Each parameter
starts with `comptime` and needs a type annotation. A trailing comma
gives E002. Data declarations accept trait bounds, for example
`where T: Equal + sort.Ordered`. An undeclared parameter gives E220 at
the parameter name in the bound.

Record literals accept `Row { x, y: 1 }` and `data.Row { item: move value }`.
An unqualified constructor starts with an uppercase letter. Fields keep
source order, allow a trailing comma and can contain nested expressions.
Shorthand `x` means `x: x`. Duplicate names give E002 at the second name.
Named variant constructors use the same fields after a variant path,
including `Choice.Pair { x, y }` and `ns.Choice(T).Pair { x, y }`.

Applied constructors such as `ns.Box(Pair(T, U)) { value }` retain
their type arguments. Only the brace turns the preceding call into a
record constructor. The parser checks named, qualified and nested type
operands at that point. An invalid operand such as `42` in `Box(42) {}`
gives E130 (driver code 33) at the operand.

In `if`, `while`, `for` and `match` headers, a brace after a name starts
the block. Parentheses, call arguments and subscripts start ordinary
expressions again, so `if check(Row { x }) {}` accepts the inner literal.
A `with` initializer may construct a record before the body, as in
`with IO = io.Writer { fd } { flush() }`.

A transparent alias such as `pub type Channel = TypedChannel(u64)`
retains its name and the original target type. The target uses the type
grammar above and can include error prefixes as in `io.Error!u32`.
An alias cannot declare type parameters. A trailing semicolon is
optional. Annotations on local bindings can use an alias, applied name
or slice directly. The comparison tool preserves these spellings even
if the alias follows its first use. Alias substitution and name collisions
remain with the reference compiler.

A distinct type retains its name, base and optional operation list, as
in `pub distinct type UserId = u64 { wrap, unwrap }`. The word `distinct`
introduces a declaration only when followed by `type`. A parameter list
gives E402 (driver code 91). Only `wrap`, `unwrap` and `base` may be
listed, in any order and at most once each. An unknown or repeated name
gives E403 (driver code 92) at that operation. A list on a private type,
even an empty one, gives E403 at the type name after syntax checks.
The reference compiler checks base eligibility, cycles, conversions and
operation access. Distinct types cannot derive equality from fields.

Module constants such as `const WORKING: i32 = -1` preserve the declared
type and initializer expression. The checker compares source declarations
before Python substitutes constant names, including forward references.
For explicit integer, boolean and text constants, a direct call gives
E705 at its opening parenthesis. Negating a matching boolean or text
literal gives E705 at the minus sign. Both diagnostics follow syntax checks.
The parser walks local alias references iteratively to detect cycles
(E709). When classifying a constant type it follows local aliases for
at most 1,024 declaration visits. Unresolved names and longer searches
defer to the reference compiler.

After syntax checks the parser evaluates local integer literals, unary
minus, references, arithmetic and shifts in the declared integer range.
A minus and its literal count as one number, allowing the minimum signed
value. Overflow, invalid shift counts and division or remainder by zero
give E706. A reference back to an active constant gives E707 at that
reference. Completed values are cached for later references. Evaluation
stops at 24 nested expression or reference steps. Unresolved imports,
aggregate initializers, bitwise operations and deeper expressions remain
available as source trees for the reference compiler.

Records, aliases, distinct types, contexts, enums, errors, traits and constants accept `pub(package)`.

Functions accept plain `fn`, `pub fn` and `export fn`. Both public spellings
set the same visibility flag in the Python frontend. A `pub(package) fn`
uses a distinct node (150) to preserve its directory restriction.
Parameters accept
value, `ref` and `mut` modes. For example, the parser's own `prepare`
takes `tokens: []Token` and `state: mut State`. Fields, parameters and
results support slices of scalar, named, applied or other slice types.
Each `[]` uses one level of type depth. The parser records the spelling
and mode without checking borrowing rules. A function parameter may begin
with `comptime`, as in `comptime T: Type` or `comptime N: usize`.
The parser records the modifier and leaves type restrictions and generic
specialization to the checker.

An `export extern "C" fn` definition must have a body. The parser reports
E210 for a different ABI or variadic parameters. A C function import
uses the same parameter parser, so a variadic import points to the
first two dots. Fixed-parameter function imports and foreign allocators
remain outside the subset.

Fixed array lengths accept integer literals, identifiers, parentheses,
unary minus, addition, subtraction and multiplication by a constant
expression. For example, `[2 * N + 1]i32` retains its entire type span.
The comparison tool normalizes that span to the frontend's affine type.

The worker accepts at most 128 operands and operators in total and
32 identifier occurrences per length. Each name contributes one to a
conservative bound on the sum of absolute coefficients and the constant.
An integer contributes its magnitude and a byte literal contributes 255.
Unary minus leaves the bound unchanged, addition and subtraction add
the two bounds, and multiplication multiplies them. An integer literal
above 2⁶³ − 1, division, remainder and a product of two expressions
each containing one unscaled symbol give E180. Products where a symbol
could cancel or have a zero coefficient, such as `(N - N) * M`, remain
outside the subset (E900). An intermediate bound above the limit or
either count above its limit also gives E900.
Parentheses, unary operands and nested binary operands share the
24-level type depth budget.
Fields, parameters, results, casts and explicit local annotations can use
nested arrays such as `[2][4]u8`. Each bracket pair uses one level of type
depth. Array expressions list elements in source order, accept a trailing
comma and allow empty lists such as `[0]Item {}`. Length and element count
agreement belongs to type checking.

An error union can appear in a parameter, record field, positional enum
payload, alias, typed local binding or cast. Examples include
`result: Error!void` and `items: []io.Error!ref Item`. A parameter's
leading `ref` or `mut` sets its passing mode. A reference inside the
type belongs to the annotation, as in `item: ref E!ref Item`. Each
reference or error prefix inside the type consumes one level of type
depth, shared with slices, fixed arrays, callbacks and type arguments.
A top-level error union uses the named type span (code 15), including
its complete success type. Only function results emit separate error
nodes.

Function results accept named error types such as `Error!void` and
`io.Error!u32`, including an applied success type as in
`LexerError!owned_list.List(Token)`. Each error prefix adds one level
to the shared type depth limit. A bare `!T` gives E316 at the bang.
A function may specify one `using` identifier after its return type or
directly after its parameters. The parser records the context without
checking capabilities. `where` clauses accept up to 32 comma-separated
entries. A function can mix trait bounds with conditions, as in
`where T: sort.Ordered + Equal, N <= 1024`. Each bound can name up to 32
traits separated by `+`. The 33rd entry or trait gives E004. A function
bound needs a `comptime` parameter of type `Type`. An invalid target gives
E220 on the function keyword after parsing, so syntax errors take priority.
The checker determines whether each expression is a valid affine
comparison.

A function can return a shared or mutable borrow, as in `-> ref Entry(V)`
and `-> mut V`. A fallible function can return `Error!ref V` or
`Error!mut V`. The latter accepts `mut` immediately after the outermost
error prefix. A closure result uses ordinary type syntax without this
special mutable mode. Each mode consumes one level of type depth. Checking
which parameter supplies the returned place belongs to the compiler.

Statements may include `if`, `else if`, `else` and `while` with the same
scalar expressions and nested statements as the function body. Blocks
may be empty. The parser accepts all plain and compound assignment operators
between supported expressions. Type checking determines whether the target
is writable and the condition is boolean. Calls, `try` and `catch` fallback
expressions can stand alone. For example, the driver uses `try outcome` inside
`with IO = core_host.stdio(host) { ... }`. The parser records the
capability name, initializer and nested statements. An `unsafe` block
(node 240) points to the keyword and contains its statements in order.
Empty and nested blocks keep their boundaries. The compiler still checks
capabilities and whether operations require an enclosing `unsafe` block.

A `task_scope name = initializer { ... }` expression (250) records the
keyword and scope name. Its first child is the initializer, followed by
the body statements counted in `value_code`. A `spawn name, operand`
expression (251) uses the same token positions and has one operand child.
Both keywords are contextual. Ordinary variables and calls retain their
meaning without the scope name and matching separator.

A `context` or `pub context` declaration (73) shares the record field
layout, keyword and name token positions and visibility code. A private
modifier on a context field gives E206 (driver code 20). A field named
`private` followed by a colon remains valid. A `defer` statement (74)
points to its keyword and has one expression child. The type checker
requires that expression to be a call.

A `fail` statement needs an error expression starting on the same line.
A bare `fail` gives E002 at the keyword. Writing `return fail E.Bad`
gives E002 at `return`. A newline can separate a bare `return` from
a subsequent `fail` statement.

Collection loops accept `for item in items` and `for mut item in items`.
Range loops accept `for i in lo..hi` and `for i in lo..=hi`. A mutable
range index gives E002 at the variable. Both bounds, the iterable and
each body statement use one more level of depth than the loop itself.
Bare `break` and `continue` are supported. Labelled loops remain outside
the subset. A label before any statement other than a loop gives E114
at the label. A name immediately after a transfer on the same line can
name a label. If more tokens follow it on that line before a terminator,
the parser reports E109 at the transfer keyword. Otherwise such a label
remains unsupported (E900). A semicolon or newline separates statements.

Literal `match` statements accept integers, byte literals, inclusive
integer ranges, booleans and strings. One arm can group several patterns
with commas, as in `1, 3..=5 { return true }`. A wildcard `_` stands
alone and comes last (E700). E701 covers invalid literal bounds, mixing
text with numeric or boolean patterns, and a variant after a literal.
A borrowed literal match gives E704. The driver maps codes 12, 13 and 14 to
E700, E701 and E704. Type compatibility, exhaustiveness and overlapping
ranges belong to checking. The subject and arm statements use one
more level of depth than the match. Arms and patterns share the node
and edge limits.

String literals, literal match patterns and error messages accept UTF-8,
JSON escapes and the Crank byte escapes `\0` and `\xNN` for NUL and a single
byte respectively. The decoded bytes must form valid UTF-8 together.
A malformed escape or invalid byte sequence gives E001 at the literal.
The tree preserves the quoted spelling.

Plain and `pub enum` declarations accept unit, positional and named variants,
such as `enum Choice { None, Number(i32), Item(Item) }`. Positional
payloads use the same type grammar and depth limit as parameters.
`Choice.None` and `Choice.Number(7)` use ordinary member and call nodes.
The parser leaves constructor resolution and duplicate checks to later
stages. Private variants give E206 and an explicit `(void)` gives E190
(driver code 21) at the variant name. A named variant such as
`Pair { x: i32, y: i32 }` requires at least one field (E190) and rejects
private fields (E206).

Plain and `pub error` declarations support named cases and includes such
as `include LexerError` and `include mem.Error`. A type must start on the
same line as `include` or the word names a case. Each case defaults to
`Type.Case` for its message. An explicit message is a quoted string with
the same decoding rules as expression strings. An error variant can have
named fields with or without a message, as in
`Token { wanted: tokens.Kind } = "a token is missing"`. The same field
rules apply as for ordinary enum variants. Generic includes remain
outside the subset (E900). The driver maps internal code 10 to E310 for duplicate
names or decoded messages, empty error enums, positional payloads and
non-string scalar messages. The driver checks syntax only and does not
expand included enums.

Field access, indexing and slices bind as tightly as calls. For example,
`rows[i + 1].count`, `read()[k]`, `items[lo..hi]` and `items[lo..].len`
parse in source order. The parser does no field lookup or bounds checking.
An omitted end needs a base that Python's `open_slice_base` permits,
such as a name or field. A call such as `read()[lo..]` gives E002 at the
bracket. Calls may target names or members, including `io.read_all(mut heap)`
and `rows[i].lookup(key)`. Calling an index or call result directly still
gives E900 at the opening parenthesis. Postfix chains use the node and edge
budgets. Each nested index, slice bound or argument adds an expression level.

The prefixes `try`, `mut`, `move` and contextual `ref` bind below calls
and above multiplication. For example, `try io.read_all(mut heap)` has
a prefix over a call, with another prefix on its argument. As in Python,
`ref` is a prefix before an identifier other than `and`, `or`, `catch` or
`as`. Otherwise it is a name. Each prefix adds one expression level.
The parser preserves the syntax without checking modes or error propagation.

An `as` cast binds below prefixes and above multiplication. For example,
`~x as u64 << 1` shifts the converted complement. Chained casts associate
to the left. Cast targets follow the same type grammar as local annotations.
The parser records the target without checking that the conversion
is legal. Between addition and comparisons, the binary operators in
decreasing precedence are shifts (`<<`, `>>`), `&`, `^` and `|`.

In addition to decimal numbers, expressions accept ASCII byte literals
such as `'A'`, `'\n'` and `'\x7f'`, hexadecimal integers such as `0xFF`
and binary integers such as `0b101`. The [lexer](selfhost-lexer.md) checks
byte escapes. The parser checks prefixed digits when it reaches the number.
The prefixes must be lowercase, have at least one digit and contain no
separators. Bad spellings such as `0X1`, `0b2` and `0x7_F` produce E001 at
the full number token. A preceding syntax error can therefore be reported
before a malformed prefixed integer. Invalid byte literals are lexer errors
and take precedence over syntax errors.

Numeric nodes retain the original spelling, including leading zeros.
A minus sign forms a separate unary node. This parser does not compute
numeric values or check whether a literal fits its annotated type.

The internal closure names `EnvPtr`, `closure_env_read` and
`closure_env_address` give E236 at the first identifier after the lexer
has checked the whole input. Comments and strings do not count. An
`own fn` type in expression position gives E130 at `own`.

Unsupported forms return E900 at the first unsupported construct, including
trait objects and foreign imports. Malformed supported syntax
generally returns E002 at the frontend’s first error token. The exceptions
above include E310 for invalid error cases and E316 for a bare `!T`.
E001 marks malformed input, including invalid UTF-8. Line comments and
double-quoted strings accept Unicode text. Identifiers remain ASCII and
a byte literal must represent one byte under the byte-literal grammar.
The driver counts offsets in bytes and columns in Unicode scalar values.
The differential checker projects Python's character offsets into the
same byte ranges for both token keys and diagnostic spans. It shares
one prefix table for an input and skips that allocation for ASCII.
E003 marks statement, expression or
type recursion reaching depth 24. E004 marks input, node, edge, parameter
or argument limits. The 257th parameter, call argument or type argument
triggers E004 at its first token.

Input is limited to 1 MiB, AST storage to 65,536 nodes and 65,536 child edges,
and parameter, call argument and type argument lists to 256 items. The stdin driver reads the full
input before the parser applies its source limit. Raising `crank run --steps`
may be necessary for large inputs because interpreter fuel is a separate limit.
The parser stops at its first error and does not implement the frontend
parser's declaration or statement recovery. Python remains the reference
compiler.

The AST uses flat `List(Node)` and `List(usize)` arenas. Each node stores a
kind, source token indices, compact value/type codes, and a contiguous edge
range. Token indices refer to the lossless lexer result, so names, operators,
and literal spellings remain source-backed. The AST stores no source views.
The caller retains source for the token lifetime. Allocation failures propagate
as `!` errors. Syntax errors return `ParseResult` records so the driver can
report their code and source span separately. Partial arenas remain owned by
the result and are released when the caller leaves scope.

`parse_with_tokens(source)` returns a `ParsedSource` that owns the tree and
the exact tokens used by the parser. The parser and checker drivers use
the same token indices without scanning the input twice. A direct source
error, such as malformed UTF-8, carries its own byte range and an empty
token list. Callers that need only the tree can still use `parse(source)`.

Node kind codes are program=1, function=2, parameter=3, binding=4, return=5,
number=6, boolean=7, name=8, call=9, unary=10, binary=11, module=12, import=13,
type=14, field=15, if=17, while=18, error enum=19, include=20,
error variant=21, member=25, index=26, slice=27, result error=28,
using=29, named, slice or fixed array success type=30, exported function=31, assignment=35,
expression statement=36, string literal=37, intrinsic name=38 and cast=39. Type codes are
0 for no annotation, 1 through 10 for `i32`, `i64`, `u8`, `u32`, `u64`,
`usize`, `f32`, `f64`, `bool`, and `str`, 11 for `void`, 12 for `i8`, 13 for `i16`
and 14 for `u16`. A function's children are its parameters, optional
signature nodes and body statements. Its `value_code` is the parameter count. Calls contain callee then arguments, binary expressions
contain left then right, and each other expression edge follows source AST
child order. `token_index` points to the source token for the node; for
ordinary functions it points to `fn`, while `aux_token_index` points to the
function name. A C export (68) points to `extern` and the function name,
matching the frontend's C entry point. For a module or import, the indices point to the keyword and the last significant
token of the line, both pointing to the keyword for an empty name. Each
has no children and uses zero for both codes. A record points to `type`
and its name. Its `value_code` is 0 for a private declaration, 1 for
`pub` and 2 for `pub(package)`. A constant (160) uses the same visibility
codes and points to its name and final type token. Its only child is the
initializer. A type alias (180) uses the same visibility codes, spans
the `type` keyword through the final target type token and has no
children. A C record (220) and an opaque C type (221) point to
`extern` and the type name with the same visibility codes as a record.
The record's children are the fields in declaration order. A field points
to its name and uses bit 0 for `private` and bit 1 for `mut` in
`value_code`. The higher bits hold the alignment in bytes, with zero
for an omitted alignment. This preserves explicit `align(1)`. A named field
type uses code 15, a slice uses code 16, a fixed array uses code 17 and a
function type uses code 18.
All store the last significant
type token in `aux_token_index`. The spelling follows the colon and any
modifier, so nested applications and slices need no extra nodes. Parameters
follow the same index convention, with a `value_code` of 0 for value
parameters, 1 for `ref` and 2 for `mut`. Bit 2 marks `comptime` independently
of these modes. Other nodes set both indices to
their primary token.

Function types such as `fn(i32) -> i32` and `own fn(i32)` can appear in
fields, parameters, results, typed bindings and casts. Local bindings
also keep the final type token in `aux_token_index`. Parameters are
unnamed, with no trailing comma. An omitted result and an explicit
`-> void` compare identically. Each parameter and result adds one level
of type depth. A 257th parameter gives E004. Both plain and owned function
types use code 18. The type span preserves `own`, callback argument
references and fallible callback results. In `ref fn(ref T) -> bool`,
the first `ref` is the enclosing parameter mode while the second belongs
to the callback type. In `Error!own fn(i32) -> io.Error!i32`, only
`Error` becomes an enclosing error node. The callback's error stays
in its result span. Each reference or error prefix inside the callback
adds one level of type depth.

Closure expressions accept an optional capture list and an optional result,
as in `fn [copy k, ref limit](x) { return x * k <= limit }`. Each capture
names a local after `copy`, `ref`, `mut` or `move`. Missing or unknown modes
and missing names give E235. Parameters must all have annotations or all
omit them. Mixing the forms gives E002 at the first untyped parameter.
The 257th capture or parameter gives E004. A statement inside the closure
adds one depth level relative to the closure expression.

A closure node (110) points to `fn`. Its children are the captures,
parameters, any result annotation nodes and then the body statements.
Its `value_code` counts only parameters. Type code zero distinguishes
an inferred result from an explicit `void`, and also marks an untyped
parameter (3). Each capture (111) points to the local name and stores the
mode token as its auxiliary index.

The function declaration's type code identifies the underlying success
type. Error nodes (28) and result modes (170) appear in source order
before the success type node (30, for codes 15 through 18). A mode
points both token indices to `ref` or `mut`. A type spans the first
to last token of its spelling. A `using` node (29) follows these
and spans the keyword and identifier. Signature nodes are leaves and
do not count as parameters. A `where` clause (100) follows any result and
`using` nodes before the body, points to its keyword and stores its
conditions and trait bounds in source order. A bound (105) spans the
parameter name to the final trait name and stores the number of trait
paths in `value_code`. On records and enums, bound nodes follow the data
parameters directly. The differential checker groups repeated parameter
names as the Python frontend does.

An ordinary enum (80) points to `enum` and the declaration name. Its
visibility code follows the record convention. Each variant is a child
in source order. A positional variant (81) points to its name and the
last token of its payload type, or twice to its name for a unit case.
A named variant (242) points twice to its name and owns field nodes (15).
Its constructor (243) points to the variant and preceding dot, with the
owner expression first and field initializers (54) following it.

A trait (120) points to the keyword and name, with the same visibility
code as a record. Each supertrait (123) spans its path. An associated type
(124) points to `type` and the declared name. Required methods (121) and
default methods (122) follow the function node convention. An empty
default body therefore stays distinct from a required method.
The comparison tool retains source declarations before Python's trait
expansion generates dispatch functions and rewrites implementation
methods. Python still runs all expansion diagnostics.

A distinct declaration (210) points to `distinct` and the type name.
The low two bits of `value_code` record visibility and bit 2 records
whether the source includes braces. Its first child (211) spans the base
type. The remaining children (212) preserve each operation identifier in
source order. The comparison tool reads the base from Python's hidden
field without exposing that field as a source declaration.

A derived equality declaration (85) points to `impl` and uses the target
type name as its auxiliary token. It has no children. For an already expanded
tree the comparison tool can also use pending implementation metadata
to recover this declaration without reading the generated method body.

An error enum points to the `error` keyword and its name. Its visibility
code follows the record convention. Children preserve declaration order.
An include points to `include` and the last token of the type. A variant
points to its identifier and its explicit message token, or twice to its
identifier for a default message. A payload-free case (21) has no
children. A named error case (244) owns its field nodes (15) in source
order, including when its message is implicit.

A failure statement (57) points to `fail` and stores its operand as the
only child. The comparison tool reconstructs the Python frontend's
implicit return, call and callee name at that keyword. The arena only
stores nodes for the source statement and its operand.

Bindings point to the name. Their `value_code` is 1 for `mut` and 0 for
`let`. An assignment points to its operator and stores the left expression
before the right expression. An expression statement points to its first
token and has one child, a call, a `try` prefix or a `catch` fallback.
A string literal has type code 10. Its value code is the number of decoded
UTF-8 bytes, including any embedded NUL. The comparison checks this
length against the Python frontend's decoded string.

A capability block (52) points to `with` and stores the capability name in
`aux_token_index`. Its initializer is the first child, followed by
`value_code` statements in source order.

A collection loop (42) points to `for` and uses the variable name as its
auxiliary token. Its first child is the iterable. A range loop (43) uses
the index variable for both tokens and begins with two children, the
lower and upper bounds. Body statements follow these expressions in
source order. A `value_code` of 1 means a mutable collection element or
an inclusive upper bound. Bare `break` (44) and `continue` (45) point to
their keywords and have no children.

A variant match (89) points to `match`, with `value_code` set to one for
`match borrow`. Its subject comes first, followed by zero or more arms.
Each variant arm (90) points to the variant identifier, with the first
owner token in `aux_token_index`. For `pkg.Choice.Item(item)` the two
indices point to `Item` and `pkg`. The binding index in `value_code`
points to `item`, or is zero for a pattern such as `Choice.None`.
A final wildcard (91) points to `_`. Arm children are body statements.
Python preserves only the wildcard line, so the comparison checks its
line and body. An applied owner such as `Choice(Box(T)).Item(item)` retains
the owner type arguments in its token span.

A shared unit arm (248) groups alternatives such as `tokens.Kind.Name,
tokens.Kind.Int`. The first variant and its owner use the same token
indices as a single arm. The remaining variants (249) precede the
statements and `value_code` counts them. Mixing owners gives E190.
A wildcard after a comma gives E700, including after a payload binding.
A nested payload followed by a comma gives E190 at its inner enum name.
Shared arms with payloads or applied owners and standalone nested variant
patterns remain outside this subset.

A named variant arm (247) keeps the same variant and owner indices.
In `tree.Stmt.If { condition, body: inner, has_else: _ } { ... }`,
the first three children are field bindings (63), followed by the body
statements. The arm's `value_code` counts those bindings. The parser
distinguishes an empty field pattern followed by a block from an empty
body. Only an explicit `field: _` can ignore a field. Duplicate field
names give E753. Matching a nested pattern in a field gives E703
(driver code 110).

A literal match (46) points to `match`. Its first child is the subject,
followed by arms in source order. Each arm (47) points to its first
pattern. Its `value_code` counts the patterns before its body statements,
with zero for a wildcard. Each pattern (48) holds its first and last
significant token indices, including a leading minus when present.
Its `value_code` is one for an inclusive range and zero for a single
literal. The differential checker recovers these source arms from
Python's synthetic binding and conditional chain. Python omits the
wildcard token, so the comparison checks its presence and body only.

A destructuring binding (62) spans the named type after `let`. Its
initializer comes first, then field bindings (63) in source order.
In `let State { key: x, y } = move s`, each binding points to its local
name and keeps the original field in `aux_token_index`. A repeated field
gives E753 there. A mutable pattern or a local named `_` gives E002.

A direct handler can follow the value of a binding, a return, a plain
assignment to a local name, or a standalone expression. For example,
`read() catch |why| { log(why) }` names the error. A handler can also
leave immediately with `return`, `fail`, `break` or `continue`. End the
statement with a newline, semicolon or closing brace. Handler statements
add one level of depth relative to the operand.

The handler node points to `catch`. An unbound handler (61) repeats that
token in its auxiliary index. A bound handler (140) stores the name
between the bars there. Its children are the operand followed by the
handler statements. The comparison tool reconstructs this form from
Python's temporary binding, error test, optional error binding and
success extraction. A single immediate transfer has the same tree as
a block containing only that transfer.

An expression fallback such as `read() catch -1` uses an ordinary binary
node (11). It has the lowest precedence, so `a catch b or c` groups as
`a catch (b or c)`. Ordinary fallbacks remain valid in conditions.
The parser reports E314 (driver code 120) at a misplaced handler's
`catch` in a `while` condition, a deferred expression, the end of a
range with a nonliteral start or an assignment through an index. It
also recognizes handlers on a conditional right operand or after an
earlier computed operand such as a function call. A literal or a simple
field access before a handler does not by itself establish an error.

A bound expression fallback such as `read() catch |e| code(e) + 1`
uses node 161. It points to the `catch` keyword and the bound name.
Its first child is the source operand and its second child is the
fallback expression, with the same precedence as an unbound fallback.
This also covers calls used as statements, including both task
fallbacks in `tests/pass/task-error-void.crk`. The comparison retains
the original name token even if the fallback never reads the error,
and restores source reads before comparing the two trees.

Nested block and immediate transfer handlers that may be valid still
give E900. Checking aliases, writes to earlier operands and captures
of bound errors in closures remains outside this subset.

An `if` or `while` node points to the keyword. Its first child is the
condition, followed by `value_code` body statements. Any remaining
children of an `if` belong to its alternative. An `else if` is a single
nested `if` there. As in Python, an absent and an empty alternative both
contribute zero children. A top-level function statement has depth zero.
The parser collects consecutive `else if` arms at one statement depth
and emits their nodes from last to first. Each condition, statement in
a braced block and recursive expression adds one level. A chain remains
bounded by the node and edge limits. For example, the dispatch in
`examples/compiler-workload/main.crk` can have more than 24 arms
while a condition reaching expression depth 24 still gives E003.

The prefix node (10) holds the operator token and its single operand.
A call (9) points to the opening parenthesis. Its first child is the callee.
For a direct numeric, buffer or byte builder intrinsic call, Python folds
the namespace and member into one name. The driver uses node 38 for that
name, with the member token first and namespace token in `aux_token_index`.
For other qualified calls the callee is an ordinary member node.

A cast (39) points to `as` and its `aux_token_index` marks the final
token of the target type. The type code identifies a scalar, a named
type (15), a slice (16), a fixed array (17) or a function type (18). Its only child is the expression being cast.

A data parameter (95) points to its name and the last token of its
annotation. These nodes precede fields or variants on their declaration.
An applied record (96) points to its constructor name. Its first child
is the complete type application, a call tree whose arguments supply
the type operands. The remaining children are field initializers (54).

A record literal (53) points to the type name and keeps the namespace
token in `aux_token_index`, repeating the type name for a bare constructor.
Each child (54) points to the field identifier and has one value child.
For shorthand the value is a name node using that same identifier token.

A member (25) points to the field identifier and has one child, its base.
An index (26) points to the opening bracket and contains the base and index.
A slice (27) uses the same token and contains the base, start and explicit
end. For an omitted end, `value_code` is 1 and the node holds only the
base and start. The differential checker reconstructs Python's implicit
`base.len` from the existing base tuple without duplicating arena nodes.

Array literals (64) point to the opening bracket and the last token of
the element type. Their type code is 17 and their children are the listed
expressions in order. An initializer such as `[96]u8 { repeat 0 }` uses
`value_code` 1 and one child regardless of the array length. The parser
checks the operand for unsupported operations such as `move` or `try`.
The checker decides which calls build copyable data. The comparison uses
one original operand when Python makes copies. For zero-length arrays
Python can discard the operand, so only its syntax and the repeat flag
are checked. A call such as `repeat(4)` remains a listed element.
An explicit fixed array binding stores the final
type token in `aux_token_index` like an array parameter.

A test declaration (78) points to `test` and uses the quoted label as its
auxiliary token. The first `value_code` children are parameters, followed by
an optional trap expectation (79) and the body statements in source order.
The trap node spans `traps` and its name. An unknown portable trap name gives
E717 (driver code 17). The inventory compares the body syntax without
executing the test.

For small inputs, run `./crank run selfhost/parser-driver.crk` on stdin.
The interpreter CLI stops printing at 64 KiB, so use the native
[corpus inventory](selfhost-inventory.md) to compare large trees such as
the parser's own source. It records unsupported forms and resource limits
separately from mismatched answers.

Run the parser differential checks with

```sh
python3 -m unittest -v \
  tests.test_selfhost_parser tests.test_selfhost_utf8_spans tests.test_selfhost_utf8_literals tests.test_selfhost_records tests.test_selfhost_alignment tests.test_selfhost_record_literals \
  tests.test_selfhost_errors tests.test_selfhost_error_types tests.test_selfhost_control_flow tests.test_selfhost_postfix \
  tests.test_selfhost_results tests.test_selfhost_functions tests.test_selfhost_slice_types \
  tests.test_selfhost_calls tests.test_selfhost_assignments tests.test_selfhost_loops \
  tests.test_selfhost_casts tests.test_selfhost_contexts tests.test_selfhost_match \
  tests.test_selfhost_fail tests.test_selfhost_handlers tests.test_selfhost_bound_catches tests.test_selfhost_comptime \
  tests.test_selfhost_arrays tests.test_selfhost_test_blocks tests.test_selfhost_function_types \
  tests.test_selfhost_closures tests.test_selfhost_storage tests.test_selfhost_generic_data \
  tests.test_selfhost_enums tests.test_selfhost_derived_equal tests.test_selfhost_keypolicy tests.test_selfhost_impls \
  tests.test_selfhost_traits tests.test_selfhost_lengths tests.test_selfhost_bounds \
  tests.test_selfhost_generic_impls tests.test_selfhost_constants tests.test_selfhost_constant_values tests.test_selfhost_alias_diagnostics tests.test_selfhost_aliases tests.test_selfhost_distinct
```
