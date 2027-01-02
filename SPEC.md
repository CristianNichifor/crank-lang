# Crank language specification — development draft

This draft is identified by its Git commit, not a language release number.
The former “v0.4 foundation contract” heading was a specification milestone,
not a published Crank release. See [versioning policy](docs/guides/versioning.md).

This specifies the implemented foundational subset. It does not adopt all goals in
the original proposal or the later v2 suggestions.

For a project built with a different snapshot, follow the
[migration guide](docs/guides/migration.md) and check the
[host support matrix](docs/status/production-readiness.md#general-purpose-candidate).
The [#290 qualification record](docs/status/qualification-290.md) identifies the tested tree and host exclusions.
The Python frontend is the reference implementation for this draft. The
[ASCII lexer](docs/internals/selfhost-lexer.md),
[scalar parser](docs/internals/selfhost-parser.md) and
[semantic checker](docs/internals/selfhost-inventory.md#bounded-semantic-comparisons)
in `selfhost/` implement
bounded subsets for differential testing. Their input limits, accepted
forms and driver error codes apply only to those tools. In particular,
a parser driver rejection of an unsupported form does not make that form
invalid Crank. Editor diagnostics and debugger displays do not change
program semantics.

## Trust boundary and assumptions

This section describes the implemented language. The [proposed additions](docs/design/full-language-spec.md)
are design work. They do not change which programs are accepted here.

**Safe source.** The checker enforces the applicable type, initialization,
move, loan, lifetime, cleanup and authority rules before execution. The
[operational contract](docs/reference/operational-contract.md) specifies
storage and control flow. A move consumes the original binding. An exclusive
loan rules out incompatible uses until the loan ends. Normal and typed-error
exits execute the applicable deferred actions and owner cleanup. A trap
ends execution without a general unwinding guarantee. An operation with a
specified dynamic check must preserve its failure behavior unless the
failure is proved unreachable on every path to that operation.

**Compiler boundary.** Parsing, resolution, checking, specialization,
lowering and all transformations that remove checks or change control flow
are trusted. The [IR verifier](crank_lang/ir/ir_verify.py) checks concrete
representation invariants. It does not reconstruct the source loan proof.
For example, dropping an index check requires a valid bound for the same
value and storage at that use. If the analysis cannot establish the bound,
keep the check. A compiler bug that removes it can invalidate safety.
Backend code generation, runtime helpers, external compilers and linkers,
and the executing interpreter, CPU or Wasm engine are also trusted.

**Host boundary.** A capability limits which operations safe code can request.
The provider must enforce the grant, descriptor identities, lifetimes,
buffer ranges and synchronization specified by the [host ABI](HOST-ABI.md).
A WASI host controls preopens and resources. A native host controls OS
handles and process state. Foreign code and unsafe operations must uphold
their documented aliasing, alignment, lifetime and calling obligations.
Pinning a dependency identifies its contents. It does not prove its behavior.

**Evidence.** A passing `--backend all` test exercises the interpreter,
native C, Clang Wasm and Direct Wasm with the supplied inputs and grants.
It gives no universal proof over other inputs, execution schedules or
hosts. Sequential task execution can pass the same test as concurrent
execution. A claim about overlap needs a separate worker participation or
blocked-peer test. A claim about a removed check needs emitted-code evidence.

## Grammar outline

```ebnf
program      = { declaration } ;
declaration  = module-line | import-line
             | [visibility] (record | alias | distinct | enum-decl | error-decl | context | const
                             | trait | function | key-policy)
             | "export" (function | c-export) | foreign-function | impl | test ;
visibility   = "pub" ["(" "package" ")"] ;
alias        = "type" identifier "=" type ;
distinct     = "distinct" "type" identifier "=" type ["{" [identifier {"," identifier}] "}"] ;
const        = "const" identifier ":" type "=" expression ;
error-decl   = "error" identifier "{" { error-variant [","] } "}" ;
error-variant = "include" type | identifier ["{" named-field { [","] named-field } [","] "}"] ["=" string] ;
trait        = "trait" identifier [":" bound] "{" { "type" identifier | signature [";"] } "}" ;
impl         = "impl" ["(" "comptime" identifier ":" "Type" {"," "comptime" identifier ":" "Type"} ")"]
               name "for" type ["where" constraint {"," constraint}]
               ("{" { function } "}" | "from" "fields") ;
constraint   = identifier ":" bound ;
bound        = name {"+" name} ;
key-policy   = "keypolicy" identifier "(" type ")" "{" "hash" ":" name "," "equal" ":" name "}" ;
name         = identifier ["." identifier] ;
record       = "type" identifier [data-params] "{" { field [","] } "}" ;
enum-decl    = "enum" identifier [data-params] "{" { variant [","] } "}" ;
data-params  = "(" "comptime" identifier ":" "Type" {"," "comptime" identifier ":" "Type"} ")" ;
variant      = identifier ["(" type ")" | "{" named-field { [","] named-field } [","] "}"] ;
named-field  = identifier ":" type ;
context      = "context" identifier "{" { field [","] } "}" ;
field        = ["align" "(" integer ")"] identifier ":" ["mut"] type ;
function     = signature block ;
signature    = "fn" identifier "(" [parameters] ")"
               ["->" type] ["using" identifier]
               ["where" constraint {"," constraint}] ;
foreign-function = "extern" '"C"' "fn" identifier "(" [foreign-parameters] ")"
                   ["->" foreign-result] ";" ;
c-export     = "extern" '"C"' function ;
foreign-parameters = foreign-parameter {"," foreign-parameter} ;
foreign-parameter = identifier ":" (foreign-scalar | ["mut"] "[]" type | type) ;
foreign-scalar = "i8" | "i16" | "i32" | "i64" | "u8" | "u16" | "u32" | "u64" | "usize"
               | "f32" | "f64" | "bool" ;
foreign-result = foreign-scalar | type | "void" ;
parameters   = parameter {"," parameter} [","] ;
parameter    = ["comptime"] identifier ":" ["mut" | "ref"] type ;
test         = "test" string ["(" parameters ")"] ["traps" trap-name] block ;
type         = name | "[" affine-integer "]" type | "[]" type | name "!" type
             | "Buffer" "(" type ")" | name "(" type {"," type} ")"
             | ["own"] "fn" "(" [type {"," type}] ")" ["->" type] ;
block        = "{" { statement [";"] } "}" ;
statement    = ("let" | "mut") identifier [":" type] "=" expression
             | "let" type field-pattern "=" expression
             | lvalue assignment-op expression
             | leave
             | "if" expression block ["else" (block | if-statement)]
             | "match" ["borrow"] expression "{" { match-arm [","] } "}"
             | [identifier ":"] "while" expression block
             | [identifier ":"] "for" ["mut"] identifier "in" expression block
             | [identifier ":"] "for" identifier "in" expression ".." expression block
             | "unsafe" block
             | "with" identifier "=" expression block
             | "defer" call
             | expression ;
leave        = "fail" expression | "return" [expression]
             | "break" [identifier] | "continue" [identifier] ;
catch        = expression "catch" ["|" identifier "|"] (leave | expression | block) ;
match-arm    = variant-pattern block
             | flat-pattern {"," flat-pattern} block
             | literal-range {"," literal-range} block
             | string {"," string} block
             | "_" block ;
literal-range = match-literal [".." "=" match-literal] ;
match-literal = ["-"] (integer | byte-literal) | "true" | "false" ;
byte-literal = "'" (printable-ascii | "\n" | "\r" | "\t" | "\0" | "\\" | "\'" | "\x" hex-digit hex-digit) "'" ;
variant-pattern = identifier "." identifier ["(" (identifier | variant-pattern) ")" | field-pattern] ;
flat-pattern = identifier "." identifier ["(" identifier ")" | field-pattern] ;
field-pattern = "{" [field-binding {"," field-binding} [","]] "}" ;
field-binding = identifier [":" identifier] ;
array-value  = "[" affine-integer "]" type "{" ("repeat" expression [","] | [expression {"," expression} [","]]) "}" ;
record-value = type "{" [field-value {"," field-value} [","]] "}" ;
field-value  = identifier [":" expression] ;
```

Arrays use `[N]T { elements }`; `[N]T { repeat value }` is the array whose N
elements all equal `value`, which is computed once or once per element. N is a
literal or a constant, not a `comptime` parameter (E180), and at most 8192 values
are written out (E181). The value must be copyable (E160) and is computed without
calls that run code, `try` or `catch`; bind such a result first. Right after the
brace `repeat` is always this word: a variable of that name is written `(repeat)`,
and `repeat(` calls a function. Records use `Name { field: value }`, where `field`
alone is short for `field: field`, also in a variant with named fields. An owning
field keeps the long form `field: move field` (E160). Record
constructor names begin uppercase in source. Comments use `//`; strings use JSON
escapes, `\0` and `\xNN`. An integer is written in decimal, in hexadecimal as `0x1f`
or in binary as `0b1010`: the same number, with the same type and range checks. The
prefix is lower case, the digits `a` to `f` may be either, there are no
separators, and a float is always decimal; anything else after the prefix is E001.
A byte literal `'a'` is another spelling of the number 97: one
printable ASCII character other than `'` and `\`, one of `\n \r \t \0 \\ \'`, or
`\xNN`, the byte with that value from `'\x00'` to `'\xff'`. It stands wherever a
number may, match ranges (`'a'..='z'`) included, and prints as a number.
Anything else between single quotes is E001; text is a string in double quotes.

In a string `\xNN`, with exactly two hexadecimal digits, is one byte of its
UTF-8 text: `"\xc3\xa9"` is `"é"` and `"\x1b[0m"` starts with an escape
character. `\0` is the zero byte, whatever follows it: `"\01"` is that byte and a `1`.
A `str` always holds UTF-8, so a string whose bytes together are not
valid UTF-8, such as `"\xff"`, is E001, also where a `[]u8` is expected. Bytes
that are no text are an array: `[2]u8 { 'a', '\xff' }`.

`pub` makes any declaration above visible to importers; `export` is the older
spelling for functions, and the only one that gives a function to C. `export` before
a type, constant, enum or error enum is E002.

**Reserved words.** `error` and `fail` name nothing (E002). `try`, `mut` and `move`
name a field or variant only, and so do the names of the built-in types, `IO` and
`context` (E104, E130, E140). `fn`, `true`, `false` and the built-in functions, such as `print`,
do not name a function (E002, E104, E108). `Host` and `stdio` do not name a local
where they are in scope (E205). Every other word of the grammar is one only at its
place, so a name may repeat it: `if`, `for` or `match` compile as the name of a
local, but a statement cannot start with that name (E002). Avoid them.

A bare return ends at a newline. Imports occupy a source line and use
`import module.path.{public_name,another_name}`.

Precedence, low to high: `catch`; `or`; `and`; `== !=`; `< <= > >=`; `|`; `^`; `&`;
`<< >>`; `+ -`; `* / %`; numeric `as`; prefix `- ! ~ try mut move`;
call/member/index/range postfix. Binary operators associate left. `flags & mask != 0`
is therefore `(flags & mask) != 0`, unlike in C. Assignment is a
statement; `+ - * / % & | ^ << >>` have a form with `=`, and `x <<= n` is `x = x << n` that
evaluates the place `x` once. Boolean operators and `catch` short-circuit. Prefix `mut` is permitted
only in a mutable call argument; `move` only in ownership-transfer positions.

## Static rules

Signatures and fields are typed; locals infer. Numeric literal types follow their
expected concrete type; without one a byte literal is a `u8`, also beside a plain
number (`'a' + 1`), and an integer an `i32`. Other numeric conversion is explicit (Integer types). Fields/bindings
cannot have `void` or runtime `Type` values. Value-recursive record and enum layouts are
rejected. All non-void functions require a syntactically provable return; loops are
handled conservatively. `E!void` functions may return without a payload. `return f()` with a void `f()` is
`f()` and then a bare `return`, in a function or closure whose result is `void`
or `E!void`; elsewhere it is E103. `f` is called before deferred calls run
and owners are released. A fallible `f()` needs `try` or `catch` when the result is
`void` (E103).

`comptime T: Type` and bounded `comptime N: usize` arguments are checked
symbolically, then specialized into concrete functions in typed IR and checked
again. Type arguments admit the concrete generic-data domain described below.
Known fields, variants, arity, module visibility and affine contracts are checked
even in unused definitions. Genuinely type-dependent operations, buffer eligibility
and ownership/origins are checked after substitution, before backend emission. Compile-time parameters precede runtime parameters, are immutable, and
cannot be shadowed. Integer parameters may also be read as runtime `usize` values;
concrete IR replaces those reads with constants. They are erased from the call ABI.

A cast may name a comptime type on either side, as in `0.0 as T` or
`n as T`: it converts like the number `T` is in each instantiation, and an
instantiation with a type that is not a number is E103. With a distinct type
it is E404, as for arithmetic: only the type's own operations make its values.
Cases: `tests/pass/generic-casts.crk`, `tests/reject/generic-cast-*.crk`.

### Integer types

`i8`, `i16`, `i32` and `i64` are signed, `u8`, `u16`, `u32`, `u64` and `usize`
unsigned; `usize` has 64 bits on every target. All follow the same rules:

- Arithmetic has the width of its operands. Nothing is promoted: both operands
  have one type (E103 otherwise), also across widths and signs, and a result
  outside that type traps integer_overflow, as 100 + 100 does in `i8` and `-128 / -1`.
- A literal takes the type it meets, and one outside its range is E103. Arithmetic on
  literals alone does the same as a whole: `(1 << 40) as u64`, `let x: u64 = 1 << 40` and
  `y | 1 << 40` beside a `u64` compute in `u64`. Every step of it must fit that type, else
  E382. A literal that meets no type is an `i32`.
- `x as T` keeps the value or traps integer_overflow; on a literal it names the type, so
  `0xCBF43926 as u32` is that number and `300 as u8` is E103.
- `~x` flips every bit of an integer: `~x` is `-1 - x` for a signed type and the highest
  value minus `x` for an unsigned one, so `~0 as u32` is 4294967295.
- A shift count has the type of the value and must be below its width (R007).
  `<<` traps integer_overflow when the result does not fit; `>>` keeps the sign of a signed value.
- Constants compute in the same width (E706), `match` is complete when its arms
  cover the range of the type, and any integer type may index (a negative index
  traps index_out_of_bounds) or count a range loop.
- A value is stored in its width, aligned to its width, in records, arrays,
  buffers and enum payloads: `{ i8, i16, u8, u16, i32 }` takes 12 bytes.

### Integer functions

The `int.*` functions need no import and take every integer type. `T` is the type
of the operands, which must agree (E103), and N its width in bits.

| Function | Result | Trap |
| --- | --- | --- |
| `int.wrapping_add`, `_sub`, `_mul(a, b)` | the low N bits of the exact result | never |
| `int.wrapping_shift_left(a, count)` | `a << count`, dropping the bits shifted out | R007 unless `0 <= count < N` |
| `int.saturating_add`, `_sub`, `_mul(a, b)` | the exact result, clamped to the range of `T` | never |
| `int.checked_add`, `_sub`, `_mul(a, b)` | `number.Error!T`, failing with `Overflow` | never |
| `int.floor_div`, `int.floor_rem(a, b)` | rounds down; the remainder has the sign of `b` | R005 for `b == 0`; R002 for the lowest value `floor_div` -1 |
| `int.rotate_left`, `int.rotate_right(a, count)` | rotation of the N bits | R007 unless `0 <= count < N` |
| `int.count_ones`, `int.leading_zeros`, `int.trailing_zeros(a)` | a count as a `T`; N zeros for `a == 0` | never |
| `int.byte_swap(a)` | the bytes reversed; E380 for `i8` and `u8` | never |
| `int.truncate(To, a)` | the low bits of `a` as a `To` | never |
| `int.convert(To, a)` | `number.Error!To`: `a` itself, failing with `Overflow` where `To` cannot hold it | never |
| `int.min_value(T)`, `int.max_value(T)` | constants of type `T` | never |
| `int.add_carry(a, b, carry)` | `{ value: T, carry: bool }`; `u32` and `u64` only | never |
| `int.mul_wide(a, b)` | `{ low: T, high: T }`; `u32` and `u64` only | never |

`core:number` has the smaller and the larger of two whole numbers for every integer
type: `number.min(a, b)` and `number.max(a, b)`. Both take two values of one type, a
literal takes the type of the other argument (`number.min(text.len, 128)`), and with two
literals the type comes first (`number.min(i32, -3, 5)`). Each argument is evaluated
once, and neither function traps. A float is E223. Fixture:
`tests/pass/number-min-max.crk`.

Counts are at the width of the type: `int.leading_zeros` of a `u16` 1 is 15. A
literal count or divisor that always traps is E382. `int.truncate` is the only
conversion that drops bits: `int.truncate(u8, word)` of 0x1234 is 0x34, and an
`i16` -1 truncated to `u16` is 65535. `To` must not be wider than the type of `a`
(E380), since `as` already widens. Another type is E380.

`int.convert` is the conversion that reports instead of trapping: where `a as To`
traps (R002) for a value outside `To`, `int.convert(To, a)` fails with
`number.Error.Overflow`, so `int.convert(u8, 300) catch 255` is 255. `To` and the
type of `a` are any two integer types, of any width and sign, also the same one;
a type or a value that is not an integer is E380.

`f64_to_bits(x)` is the IEEE 754 bit pattern of an `f64` as a `u64`, and
`f64_from_bits(bits)` the `f64` with that pattern; `f32_to_bits` and
`f32_from_bits` do the same between `f32` and `u32`. Neither direction changes a
bit or fails, so a NaN keeps its payload.

`float.sqrt(x)` is the square root of an `f32` or `f64`, rounded to the type of `x`
(E380 for another type). Like the float operators it never traps: the root of a
number below zero is NaN, and of `-0.0` it is `-0.0`. Where a negative number is a
mistake, test `if x < 0.0 { ... }` before the call, or `root != root`, which only a
NaN fulfils, after it. A bare `sqrt(x)` is E384 unless the program declares a
function of that name. Fixtures: `tests/pass/float-sqrt.crk`, `tests/reject/sqrt-bare-name.crk`.

### Explicit SIMD

Import `"base:simd"` to use `simd.Vector(T, N)`. The element type and lane count
are compile-time arguments. The admitted shapes are:

| Lane type `T` | 128-bit count `N` | 256-bit count `N` |
| --- | ---: | ---: |
| `i8`, `u8` | 16 | 32 |
| `i16`, `u16` | 8 | 16 |
| `i32`, `u32`, `f32` | 4 | 8 |
| `i64`, `u64`, `f64` | 2 | 4 |

Other shapes are E385. The lane count uses the affine integer expression
rules below. Generic functions may infer a type and lane count from a vector
parameter, and concrete specializations recheck the shape. Generic records
and enums still accept only type parameters.

A vector is a copyable nominal value whose identity includes both arguments.
A 128-bit vector occupies 16 bytes and a 256-bit vector occupies 32 bytes.
Both have alignment 16. Lane zero is first in memory,
followed by increasing lane indices, each using its scalar representation.
Vectors can be passed by Crank functions and stored in records, arrays and
buffers. Construction, projection and indexing of the compiler-owned storage
are private. A vector or composite containing a vector cannot cross the C ABI
(E389).

The following operations evaluate their runtime arguments in order, copying
their values. The operations themselves require no allocator or host
permission and cannot fail for admitted inputs. Evaluating an argument
retains its effects and permission requirements.

| Operation | Result |
| --- | --- |
| `simd.splat(T, N, x)` | A vector whose every lane is `x: T` |
| `simd.from_array(a)` | A vector formed from the elements of a fixed array `[N]T` |
| `simd.to_array(v)` | A copy of the vector's lanes as a fixed array `[N]T` |
| `simd.extract(v, lane)` | A copy of the indexed lane as `T` |
| `simd.replace(v, lane, x)` | A copy with lane `lane` replaced by `x: T`, leaving `v` usable |
| `simd.wrapping_add(a, b)` | Corresponding integer lanes added modulo the lane width |

The lane index in `extract` and `replace` must be a compile-time integer
in `0..N-1` (E386), including after specialization. Vector arithmetic is
through qualified functions. Unsupported operators or floating-point
`wrapping_add` are E387. Equality `a == b` compares each corresponding
lane with scalar equality, and `a != b` is its complement. NaN compares
unequal to itself and positive and negative zero compare equal. Both
equality and `wrapping_add` require the same vector shape (E388). Direct
vector equality is supported in this slice. Conformance to the generic
`Equal` trait is pending.

[`core:simd_slice`](docs/reference/simd-slice.md) copies complete vectors
to and from slices. Offsets count elements. `load(T, N, data, offset)`
reads N lanes and `store(T, N, mut out, offset, value)` writes N lanes.
No vector alignment is required. If the starting offset is past the end
or fewer than N elements remain, both report `Error.OutOfRange` and
the destination of a store is unchanged.

[`core:simd_int`](docs/reference/simd-int.md) supplies `wrapping_sub`
and `wrapping_mul` for two integer vectors of the same shape. Each lane
uses the corresponding scalar wrapping operation. The same module exports
`saturating_add`, `saturating_sub` and `saturating_mul`. These clamp the exact
sum, difference or product independently to each lane type's range, just
like the corresponding scalar `int` operations. The result retains
the input shape. Floating-point lanes are rejected at specialization (E380).
`sum_bytes(a)` returns the exact sum of all unsigned byte lanes as a `u64`.

[`core:simd_mask`](docs/reference/simd-mask.md) supplies per-lane
`equal`, `less` and `less_equal` comparisons for two vectors of the same
shape `V`. Their result is a `Mask(V)`. Lane zero occupies the low bit.
`bit_and`, `bit_or` and `bit_xor` combine two masks of the same shape
lane by lane. `bit_not` inverts each lane. These operations return a
`Mask(V)` with unused bits cleared. `count` returns the number of true
lanes as a `usize`. `first(mask)` returns the lowest true lane index as a
`usize`, or N when all lanes are false. `bitmask` returns a `u32`, using
every bit for a 32-lane vector. All mask operations, including `bitmask`, `any`
and `all`, ignore input bits beyond the lane count.
`select(mask, a, b)` copies each lane from `a` when its bit is set and from
`b` otherwise. Both inputs must have shape `V` and both are evaluated.

[`core:simd_float`](docs/reference/simd-float.md) supplies `add`, `sub`,
`mul`, `div`, `square_root`, `abs`, `min`, `max` and `select_less` for four or eight
`f32` lanes or two or four `f64` lanes. The operations preserve lane precision. `min` and
`max` propagate NaN and order negative zero below positive zero.
`select_less(a, b)` takes `b` only where `b < a`. The reductions
`reduce_min` and `reduce_max` follow the same extrema rules.
`reduce_add` sums adjacent pairs before adding their sums. `reduce_mul`
multiplies adjacent pairs before multiplying their products. Repeat this
pairing in lane order until a single value remains. For two
lanes each reduction performs just one operation. `dot(a, b)` is
`reduce_add(mul(a, b))`. Every intermediate rounds to the lane precision,
including the products before addition.

Logical width does not require the CPU to support a register of that
width. A backend can lower a 256-bit operation to two 128-bit blocks or
scalar lanes. Evaluate operands once, preserve all other lanes on replacement,
and compare both halves for whole-vector equality.

Hosted `--target native` builds on x86-64 and AArch64 use Clang vectors
for integer vector wrapping addition, subtraction and multiplication,
and for floating-point vector addition, subtraction, multiplication
and division. This mode also selects native floating-point `min`, `max`,
`select_less`, `abs` and, on Clang with `__builtin_elementwise_sqrt`,
`square_root`.
Both integer and floating-point vectors support native
whole-vector equality and inequality, the per-lane comparisons
`simd_mask.equal`, `simd_mask.less` and `simd_mask.less_equal`, and
bit-preserving selection with `simd_mask.select`. For four `f32` lanes,
`simd_float.reduce_add` and `simd_float.reduce_mul` combine the two adjacent
pairs in parallel before combining their rounded results. The four-lane extrema reductions compare adjacent pairs
in parallel, preserving NaN propagation and signed-zero order. Vector
lowering preserves the value representation and scalar lane semantics.

Hosted core builds with `--target wasm --wasm-backend direct` emit
standard SIMD128 for supported integer, floating-point, and mask
operations. For 256-bit shapes Direct Wasm uses paired SIMD128 blocks
for supported primitives. Wide library arithmetic, reductions, lane
comparisons and mask selection use scalar loops. If the module uses
SIMD128, it advertises that requirement
in `module.features.json` and the Wasm `target_features` section. `--scalar`
selects scalar lowering in both build modes. Other targets and profiles,
dual-target builds, WASI and component builds, C source emission, and the
`crank run` and `crank test` commands keep scalar lowering.

Array lengths and integer compile-time arguments accept literals, integer comptime
parameters, addition, subtraction, and multiplication with a constant operand.
Canonical affine forms establish shape equality, e.g. `N + N + 1 == 2 * N + 1`.
Runtime locals, calls, division, nonlinear products, and general compile-time
execution are not accepted in these expressions. A concrete length must be in
`0..1048576`; this is an element-count limit per dimension, not a total layout or
stack-space guarantee. Concrete specializations recheck lengths and operations.

`where N >= 1, N <= 1024` declares explicit requirements. Supported comparisons
are `==`, `<=`, `>=`, `<`, and `>`. Commas conjoin requirements. Calls must prove
requirements using canonical matching assumptions or per-parameter integer
intervals. Unknown proofs are rejected, including in unused generic functions.
No general integer solver, relational elimination, or path-sensitive branch proof
is used. Declared requirements are rechecked with concrete arguments on specialization.
An impossible symbolic requirement can describe a function with no valid instances.
Runtime index/range checks remain; a bound on N does not establish a slice's length.

Limits: integer comptime values `0..2147483647`, 128 expression nodes, 32 nonzero
symbol terms, 63-bit coefficient magnitudes and 32 declared constraints per function.
Forwarded symbolic arguments must be proven within the integer domain. Specialization
reuses identical type/value argument tuples, including recursive calls. Exceeding
a limit produces a diagnostic; these limits do not bound total source or build size.

**Copies without end.** A program may have any number of specializations, of generic
functions, of generic data and for closures. What is refused is a chain of copies that
never ends:

- A type argument nests at most 64 levels: `Buffer(i32)` has one, `Buffer([]i32)` two.
  A function that calls itself, directly or through others, with a larger type each
  time reaches the limit and is **E183**. The message names the function that starts
  the chain and its first copies: `main starts a chain of copies of f whose types nest
  more than 64 levels: main -> f(i32) -> f(Buffer(i32)) -> f(Buffer(Buffer(i32))) -> ...`.
  A condition at run time does not end the chain, since every call in the body asks for
  its copy. A chain whose type names pass 4096 characters first is E183 too.
- A function with a `ref fn` parameter that passes a new closure to itself more than 64
  times in one chain is E183. Passing on the closure it was given is not such a chain.
- A short program can still ask for very many copies that do end: when each of `n`
  functions calls the next one with two different new types, the last one has `2^n`
  copies. The compiler makes them all, which is slow and not wrong. This is a known
  limit, and no count stops it.
- Compile-time integers cannot make one. A call that counts up or down has no proof that
  its argument stays in the range, so it is E181 or E182 at the definition.

A call passes every comptime argument or none. With none, the checker infers the
whole comptime block locally and rewrites the call to the explicit form
before specialization, so keys, budgets and every
backend see the program as if the arguments had been written. Matching is exact
and structural, left to right: a `Type` parameter binds where the declared type
names it (`T`, `[]T`, `Box(T)`), a `usize` parameter only where it is a bare
array length (`[N]T`, not `[N + 1]T`). Nothing is widened, viewed or borrowed to
make a match. Runtime argument types bind first. A known expected result
(for example a local annotation, return type or concrete parameter type)
can fill remaining slots by the same structural match. Thus
`let x: u8 = keep(7)` can select `keep(u8, 7)` for `keep(comptime T: Type, x: T) -> T`.
A known success type can also supply the expected type for a fallible call
under `try` or `catch` with a fallback value. A `catch` handler block
does not forward the expected type. The callee keeps its own error set.
A numeric literal binds nothing and is typed after these facts. E360 reports
an undetermined parameter or an inferred type with no spelling as a comptime
argument. E361 reports conflicting bindings. Passing only
part of the block stays E108. An inferred `Type` argument gets the same bound
checks as a written one (E223), and once bound it fixes its associated types, so
a later `fallback: T.Item` argument is checked against them. A function with a
`for mut` over a comptime type takes its comptime arguments explicitly (E360).
`crank check --explain-generics` prints each rewritten call. Data constructors
can take their arguments from an expected type. Type positions still require
explicit arguments.

`let` prevents mutation through that binding, including its fields/elements. A
mutable parameter requires `mut` at the call site. Overlapping argument roots are
rejected if one has exclusive access. Mutable iteration blocks the original
collection root; buffer iteration also blocks root access to keep its storage
stable. These rules are conservative: disjoint indices are not proven independent.

Disjoint field borrows: the block covers the iterated place's field path, not
the whole root. A place's field path is the field names from its root binding up
to the first index or dereference (`map.buckets[b].items` has path `buckets`).
While a field-path iteration is active, another place of the same root may be
read, written, mutably borrowed or iterated when the two paths differ at their
first divergence (`map.keys` beside `map.buckets[b].items`). A path that is a
prefix of the other overlaps: the root itself, the same field, and any sibling
reached past an index (`map.buckets[1].seen` beside `map.buckets[0].items`)
keep E112, and the origin checker keeps E172 for the same overlaps.

Iteration through a reference (a `mut` parameter, or the element alias of an
outer iteration) blocks only the walked path too. A read-only iteration whose
elements are borrowed (`for pair in h.items` over owning elements) loans only
`items`, so `h.tag` stays writable and `mut h.items` or a whole `mut h`
keeps E172. A mutable iteration through an outer element alias
(`for mut x in pair.left` inside `for mut pair in h.items`) holds `left`
relative to `pair`: `pair.count` and a root field disjoint from the outer
path (`h.tag`) stay accessible; `pair.left`, `pair` as a whole, and any
place under the outer path reached from the root (`h.items[0].count`) overlap.

The arguments of one call apply the same rule. A `mut` argument that names a
field path of a record (`mut p.right`) holds only that path for the
call, so another argument may read, view, or mutably pass, a place whose path
diverges from it (`p.left[0]`, a `[]i32` view of `p.left`, `mut p.count`, or
the element of an active `for mut item in p.left`). What a call returns, a slice
or a `ref`, reaches the paths of the call's arguments: `put(mut p.last, key(p.leaf, 2))`
is accepted, and `put(mut p.last, whole(p))` is not, since `whole` may return any part of `p`. Places under an element
alias compare at the innermost alias both share, so `add(mut pair.count,
pair.left[0])` and `swap(mut item, mut p.count)` are admitted. What an outer
call lends as `mut` keeps its path for the calls nested in its later arguments. What
it holds read-only they see whole. An inner call that may change the root has a
rule of its own (below). An argument that reaches the whole root (`p`), the same or a prefix path overlaps, unless it is a settled read (below): E112 in the
checker, E172 in the origin checker.

The same holds for a record with view fields: `scan(mut p.tokens, p.text)` lends
a buffer of `p` beside the text `p` borrows. A view field never points into the
record that holds it, so nothing the callee does to `tokens` can move or free
what `text` shows. What the views borrow stays pinned: `scan(mut p.tokens, mut
source)` overlaps when `p.text` is a view of `source`. A `mut []T` field is lent by
itself too: `put(mut w.out, mut w.at)`, `put(mut w.out, w.text)`. No other field
reaches what it can write, because a record in which two fields would do so is
refused when it is made or changed (E172), its view fields are fixed (E245), it is
never stored in another value (E713) and never has a field that owns what `out`
borrows. The array or slice behind `w.out` stays pinned (E112, E172).

A reference field is lent beside the others too: `emit(mut s.out, s.env)`,
`emit(mut s.out, s.env.names[0..])`, `swap(mut s.at, mut s.count)`. A path ends at the
reference, so all that `s.env` shows counts as `env`. It is never storage of `s`: the
field is fixed when the record is made, a record cannot refer to itself (E245), what a
reference shows holds no view and no reference, and no `mut []T` field reaches it
(E172). What `s.env` refers to stays pinned: `emit(mut s.out, mut e)` overlaps when `s`
was made with `ref e`. The whole record beside one of its fields, one field twice and two
elements of one buffer still overlap (E112). Any field of
a record with a trait view or, in a generic body, a type parameter is lent with the
whole record (E112). An index operand
or slice bound made of names, fields and arithmetic is evaluated before the call
and holds nothing, so `scan(mut p.tokens, p.text[p.at..])` is accepted; with a call
in it, the argument holds the whole root.

A local `ref` made from a field path (`let target = ref build.plan.targets[at]`)
holds that path until its last use, and a `mut` result holds the paths of its
arguments (`let notes = mut notes_of(mut build.plan)` holds `build.plan`). Places
whose path diverges (`build.records`) can be written and lent meanwhile. The
same field, a prefix of it and the whole record keep E172 or, for a `mut` result, E715.
A slice local holds paths too: that of its place (`let bytes = view(p.tokens)`), or
those of the arguments that the call it comes from can return. The same goes for a
`ref` that a call returns and for a read-only `for` over such a view. A record made
from the view holds the whole root.

A `mut` argument is only an address until the callee starts. Arguments are
evaluated left to right, so the place, its index operands and its bounds check
come first, and then every later argument still sees the old value. A later
argument may therefore read the lent root when it is a settled read:
`buffer.push(mut xs, xs.len)`, `take(mut r, r.end)`,
`add(mut xs[1], sum(view(xs)))`, `declare(mut t, Entry.Module(t.items[i].file))`,
`move_to(mut t, t.items[i].at)`. All of these must hold:

- its value and its parameter are plain data, passed by value: a number, a `bool`,
  or an array, record or enum of them. The argument is copied before the callee
  starts. A distinct type counts as its base. Views, `ref` parameters, values that
  own something and closure captures of the root stay in use during the call and
  are refused;
- evaluating it only reads the root, or changes it in an inner call (below). It
  has no `move` of the root, and no call that could change it through a `using`
  context;
- it is made of names, literals (also of plain records, arrays and enums), fields,
  indexing, operators, casts, `try`, `catch` with a plain fallback, and direct calls.
  Raw pointer operations, foreign calls and calls of function values are refused.

`Checker.mark_settled_read` decides this for both checkers, so they agree. A
type parameter is not plain data inside a generic body (E112); a buffer
intrinsic there is judged for each instance (E172). The order counts: a `mut`
argument after a read of its root (`take(r.end, mut r)`) still overlaps. Only a
new plain value may come before it: the result of a call, an enum constructor or
a literal of a record or an array (`put(Shape.Square(r.n), mut r)`). For every
refused argument, bind the value with `let` before the call.

An inner call may also take the lent root as `mut`:
`push(mut p.out, try next(mut p))`, `buffer.push(mut p.out, next(mut p))`,
`add(mut n, step(mut n))`. It runs to its end before the outer callee starts, and
the outer callee finds what it left, also when it replaced `p.out`. All of these
must hold:

- every earlier `mut` argument that shares the root is a name or a field path of
  that same name, without an index. Such a place never moves. An element
  (`mut p.out[0]`) or an argument for a `mut []T`, allocator or trait parameter is
  an address that the inner call could free, and is refused;
- no earlier argument that stays in use (a view or a `ref`) and no live view
  shows the root (E172);
- the inner call obeys the rules of this section by itself.

The result of an inner call may be a number, a `bool`, or an array, record or
enum of them. It is a new value, so a `mut` argument after the inner call may name
the root too: `put(next(mut p), mut p.out)`. The arguments of a spawned task are
not covered (E112).

During a call, the storage of a `mut` argument is reachable only through
that parameter. No other argument may share its root except through disjoint
field paths, provably disjoint subslices or a settled read that finishes
before the call (E112). This includes roots nested in argument expressions
and the `using` context. No read-only view of the root may remain live
(E172). Lending a local record that holds only plain data, storage of its own and
read-only views writes the record, never the bytes that its views show. Other
views of those bytes may be live, as `data` is in
`while b.at < data.len { take(mut b) }` for a `b` made over `data`. The bytes
stay pinned while `b` or a view of them is live.
A `mut` local that holds a bare slice view may be set again, never written through ("Read-only views and origins").
View fields in records pin their backing storage while the record is live.
Returned fields follow the origin rules below (E120, E245, E713, E714,
E715, [stored views](docs/reference/stored-views.md)). There are no mutable
globals. Backends rely on this exclusivity. Direct Wasm
keeps a scalar `mut` parameter in a local and writes it back only around calls
that lend it and before returning; emitted C declares scalar `mut` parameters
`restrict`. A trap aborts the program, so a value not yet written back is never
observed; an error return writes it back first.

### Range loops

`for i in a..b { ... }` runs its body with `i` equal to `a`, `a + 1` and so on,
and stops before `b`, as the slice `x[a..b]` does. When `a >= b` the body never
runs.

`for i in a..=b { ... }` includes the end. When `a == b` it runs once.
When `a > b` it runs zero times. Both forms count upwards. A slice end
remains exclusive. The inclusive end alone cannot prove an index safe.
For example, the last iteration of `0..=items.len` would index past the
end of `items`.

- Both ends are evaluated once, `a` first. A change of a variable that `b`
  names does not change the number of rounds.
- Both ends have one integer type, which `i` takes; any other type, a float
  included, is E103. An integer literal, or arithmetic on literals, takes the
  type of the other end; two literals give `usize`,
  or `u8` when one is a byte literal (`for c in 'a'..'z' + 1`). To count from a
  negative literal, give it a type: `for i in -3 as i32..3`.
- `i` is visible in the body only and may hide an outer name, which `a` and `b`
  still see. Assigning it or lending it `mut` is E110. A mutable
  range binding such as `for mut i in a..b` is E002.
- `continue`, with or without this loop's label, ends the round: deferred calls
  and owners of the body are cleaned up once. An inclusive loop exits at
  `i == b` before stepping, even on `continue`. The step runs only
  while `i < b`, so it never overflows, even when `b` is the largest value of
  the type.
- A `--no-trap` build accepts that step without a check (it is not E720) and
  nothing else: the step node carries `step_proof`, set only by
  `crank_lang/frontend/range_loops.py`. An addition the user writes, `i + 1` in the body included,
  an end expression that can trap, and an index that is not proven in range stay
  E720. Without `--no-trap` the emitted code does not change.

The checker turns a half-open loop into `mut i = a` and `while i < b { ...; i += 1 }`
(`crank_lang/frontend/range_loops.py`), and `b` is first read into a local unless it is a literal, or
a variable or `.len` that the body cannot change. A body without `continue`,
`defer` or a local named `i` emits exactly the code of that `while`. Otherwise the
body is a block of its own before the step; a `continue` jumps to the end of that
block, so each loop has one step. Direct Wasm leaves the overflow check out of a
step that a `continue` reaches.

The inclusive form checks `i <= b` at entry and exits on `i == b`
before the generated increment. This avoids computing `b + 1`.

```crk test
test "the final byte needs no successor" {
    mut rounds = 0
    for byte in 254 as u8..=255 {
        rounds += 1
        if byte == 255 { continue }
    }
    assert_equal(rounds, 2)
}
```

### Labelled loops

`outer: while cond { ... }` and `outer: for x in xs { ... }` give a loop a
label. `break outer` leaves the loop labelled `outer`; `continue outer` starts
its next iteration (a `for` advances its index, a `while` tests its condition
again). The label follows the keyword on the same line, as a bare `return` value
does; a keyword there is not a label. Without a label, `break` and `continue` target the innermost loop, as
before; a label may also name the innermost loop.

A label is in scope in its loop's body only, and a function or closure body
starts with no labels in scope, so a jump never leaves a function. Errors:

- E106: `break` or `continue` outside any loop.
- E109: the label names no enclosing loop of the same function, including a
  sibling loop that has ended or a loop outside the closure being checked.
- E113: a loop reuses the label of a loop that encloses it. Sibling loops may
  share a label.
- E114: a label precedes a statement other than `while` or `for`.
- E307: the jump would leave a `task_scope` block.

### Endless loops

`while true`, with the literal as its whole condition, ends only by a jump or a
`return`. Without a reachable `break` that names it, control never passes the loop:
a function may end in one without a `return` (E105), a `catch |e| { ... }` block may
end in one (E314), and a `MustConsume` value declared before it does not reach the
end of its scope (E331). Any other condition may be false, so it may fall through.

A labelled jump runs the same cleanup as an unlabelled one, for every scope it
leaves: deferred calls in reverse order, then owners, innermost scope first.
Emitted C uses `break`/`continue` for the innermost loop and a `goto` to a label
placed only on loops that a labelled jump leaves; Direct Wasm branches to the
target loop's block. Programs without labels emit the same code as before.

### String bytes

`view(s)` on a `str` returns a `[]u8` over its UTF-8 bytes. It copies only the
pointer/length descriptor, never the bytes, so `view(s).len == s.len`. Like every
view it is read-only: nothing is written through a local view, `mut` or not, and
`mut` arguments reject views (E110), and a `str` is never a `mut []u8`
argument (E103). Indexing traps out of bounds as for any slice. The bytes of every
`str` live for the whole program, so its view borrows nothing: the view may be
bound, kept in a record and returned, also when the `str` is a local, an element or
the result of a call, and it keeps its text when the variable gets another one.

A string literal where a `[]u8` is expected is `view("...")` and compiles to the
same code: an argument, a returned value, a `let line: []u8 = "..."`, a `[]u8`
record field as in `Line { text: "..." }` (E714 for a `mut []u8` field), and either
side of `==` or `!=` against a `[]u8`, `[N]u8` or `Buffer(u8)`. This is a rule for
the literal only: a `str` variable there is E103 and needs `view(name)`. Either view
is still read-only: a `mut []u8` parameter cannot be
pointed at it (E171), and no field, subslice or `for mut` reaches it for writing
(E110, E245, E714). A literal given to a `[]T` parameter binds no comptime
parameter, like a number (E360).

`str` bytes are immutable on every backend. A `str` comes only from a literal
or a runtime failure message that is itself a literal; no operation builds a
`str` from runtime bytes, no `str` comes from C (E210, E213, E215, E325) or through
a raw pointer (E370), and no such way may be added: storing a `str` in an element
and the views above rely on it. Native and Clang Wasm emit C string literals, Direct
Wasm interns them in its static string pool, and the interpreter keeps an
immutable string whose views are copies. Every write route through `view(s)` or
`bytes(s)` is rejected: indexed assignment and `mut` arguments, foreign
`mut []u8` included (E110), `for mut` (E110, E122), and a
`str` as a `mut []u8` argument (E103). A read-only foreign `[]u8` parameter is
declared `const uint8_t *`.

### Byte search and moves

`core:bytes` works on `[]u8` without allocating:

- `index_of(data, byte)` and `index_of_from(data, byte, from)` give the first
  position as `Option(usize)`; a `from` past the end gives `None`. The search
  agrees with the byte loop at every length and alignment. It is the intrinsic
  `bytes_find`: `memchr` natively and eight bytes at a time on both Wasm
  backends.
- `until(data, byte, from)` is the view of `data` from `from` up to the next
  `byte`, without it, or to the end when there is none; it is empty when `from`
  is past the end.
- `until_any(data, set, from)` is the same up to the next byte that is one of the
  bytes in `set: []u8`, and `while_any(data, set, from)` the view of `data` from
  `from` on as long as its bytes are in `set`. Both are empty when `from` is past
  the end. An empty set stops nowhere and holds nothing. `until_any` tests eight
  bytes at a time and its cost grows with the bytes in `set`, so a set is a few
  bytes: `bytes.until_any(text, "<>&", at)`.
- `visible_ascii_end(data, from)` returns the first offset at or after `from`
  outside the inclusive byte range 33 through 126 (`!` through `~`). It returns
  `data.len` if no such byte remains or `from` is past the end.
- `last_index_of(data, byte)` gives the last position as `Option(usize)`.
- `less(left, right)`: whether `left` comes before `right` in the order of their
  bytes. A prefix of the other comes first.
- `starts_with(data, prefix)` and `ends_with(data, suffix)`; an empty prefix or
  suffix always matches. `trim_end(data, set)` is `data` without the bytes of
  `set` at its end. Trimming ASCII blanks at both ends is `trim_ascii` in
  `core:views`.
- `strip_prefix(data, prefix)` and `strip_suffix(data, suffix)` remove one
  matching prefix or suffix. They return `Some` of the remaining view of
  `data` on a match and `None` on a mismatch. A whole-input match leaves
  an empty view. An empty prefix or suffix leaves the view unchanged.
- `digit_value(byte, base)` gives the value of an ASCII digit as `Option(u8)`, for
  a `base` from 2 to 36 with letters of either case from 10 on, and `None` for any
  other byte. A larger `base` is as 36; 1 has the digit `0` alone and 0 has none.
- `split(data, separator)` is a value that `for` walks, bound to a name first:
  each part is a view of `data`, and `n` separators give `n + 1` parts, some
  of which may be empty.
- `split_terminated(data, terminator)` yields one borrowed view per terminator
  and a final view if bytes remain. Empty input yields no views. A leading
  terminator or adjacent terminators preserve empty fields. For example,
  `bytes.split_terminated(arguments, 0)` walks the NUL-terminated arguments
  from `os.args` without adding another argument at the end.
- `split_once(data, separator)` gives `Option(bytes.SplitPair)`. Its `Some`
  payload holds two read-only views, `left` before the first matching byte and
  `right` after it. Either view may be empty, and later separators stay in
  `right`. `None` means no match, including empty input. The separator is any
  `u8`, including NUL. The views retain the origin of `data` and allocate no
  storage.
- `copy_within(mut data, start, end, to)` copies `data[start..end]` to begin at
  `to`, as if through a second buffer when the ranges overlap. It traps (R004)
  unless `start <= end <= data.len` and `to + (end - start) <= data.len`, and
  then no byte has changed. It is the intrinsic `bytes_move`: `memmove` natively
  and one `memory.copy` on both Wasm backends.
- `read_le(T, data, at)` and `read_be(T, data, at)` give the integer `T` of 16,
  32 or 64 bits whose first byte is `data[at]`, least or most significant byte
  first; `write_le(T, mut data, at, value)` and `write_be` store it. `at` may
  have any alignment. Each has one bounds check and traps (R004) unless all its
  bytes are inside `data`, and then no byte has changed. `i8` and `u8` are
  E380: one byte is `data[at]`. They are the intrinsics `load_little_endian(data, T, at)`
  and `store_little_endian(mut data, T, at, value)`, with `int.byte_swap` for `be`.

### Numeric network addresses (`core:net_address`)

`IPv4Address` holds four `u8` octets and `IPv4Endpoint` holds an address
and a `u16` port. These are ordinary copyable values. They carry no authority
to open sockets, perform DNS lookup or access the host.

- `parse_ipv4(data: []u8) -> Error!IPv4Address` accepts four nonempty ASCII
  decimal octets (0..255) separated by dots. An octet has no leading zero
  unless it is zero. Any other input is `Error.InvalidAddress`.
- `parse_ipv4_endpoint(data: []u8) -> Error!IPv4Endpoint` accepts that
  address followed by a colon and an ASCII decimal port (0..65535), again
  with no leading zero unless it is zero. A missing colon is
  `Error.InvalidEndpoint`; an invalid address or port is
  `Error.InvalidAddress` or `Error.InvalidPort`, respectively, with the
  address checked first. Whitespace, signs, hostnames and IPv6 are refused.
- `encode_ipv4_endpoint(endpoint)` returns a `[6]u8`: the four address
  octets in order, then the port in big-endian byte order.
  `decode_ipv4_endpoint(data: []u8) -> Error!IPv4Endpoint` decodes exactly
  six bytes; every other length is `Error.InvalidEncoding`. All six-byte
  sequences represent numeric endpoints. This encoding is independent of
  OS socket address layouts.

- `parse_ipv6(data)` returns an `IPv6Address` with 16 network-order octets.
  Accept eight groups of one to four hexadecimal digits, optionally compressing
  one or more zero groups with a single `::`. A final strict dotted IPv4
  address may replace the last two groups. Zone identifiers are rejected.
  Invalid input fails with `InvalidAddress`.
- `parse_ipv6_endpoint(data)` requires `[address]:port` and returns an
  `IPv6Endpoint` with the IPv6 address and a `u16` port. Missing delimiters
  give `InvalidEndpoint`. The decimal port uses the IPv4 rules.
  `encode_ipv6_endpoint` and `decode_ipv6_endpoint` use exactly 18 bytes,
  the 16 octets followed by the big-endian port. Other lengths fail with
  `InvalidEncoding`.
- `write_ipv4_endpoint(endpoint: IPv4Endpoint, out: mut []u8) -> Error!usize`
  writes the dotted decimal address, a colon and the decimal port. The
  longest result is 21 bytes.
- `write_ipv6_endpoint(endpoint: IPv6Endpoint, out: mut []u8) -> Error!usize`
  writes `[address]:port` in at most 47 bytes. Use lowercase hexadecimal
  groups with no leading zeroes, compressing the first longest run of at
  least two zero groups to `::`. Only IPv4-mapped addresses use a dotted
  tail, as in `[::ffff:192.0.2.1]:443`.

Both writers use ASCII, omit leading zeroes in decimal numbers and return
the number of bytes written. They leave the remaining bytes unchanged and
append no terminator. If the result would exceed `out.len`, they fail with
`Error.NoRoom` and leave the entire buffer unchanged.

`Address` is a copyable enum with variants `IPv4(IPv4Address)` and
`IPv6(IPv6Address)`. It represents a numeric address without a port.

- `parse_address(data: []u8) -> Error!Address` uses `parse_ipv6` when the
  input contains a colon and `parse_ipv4` otherwise. It accepts a bare
  address only. Brackets, endpoint syntax, hostnames and scope identifiers
  fail with `Error.InvalidAddress`.
- `write_ipv4(address: IPv4Address, out: mut []u8) -> Error!usize` and
  `write_ipv6(address: IPv6Address, out: mut []u8) -> Error!usize` use the
  canonical address spelling and buffer rules of the endpoint writers,
  omitting brackets and port. The maximum lengths are 15 and 39 bytes,
  respectively. `write_address(address: Address, out: mut []u8) -> Error!usize`
  selects the writer by family.
- `with_port(address: Address, port: u16) -> Endpoint` combines the address
  and port without changing the address family. Port zero is valid.

`Prefix` is a copyable record with fields `network: Address` and
`length: u8`. Equality compares both fields. A network prefix describes
a set of addresses and grants no network access.

- `prefix(address: Address, length: u8) -> Error!Prefix` keeps the first
  `length` bits in network byte order and clears all remaining bits.
  IPv4 allows 0 through 32 bits and IPv6 allows 0 through 128 bits.
  Larger lengths fail with `Error.InvalidPrefix`.
- `parse_prefix(data: []u8) -> Error!Prefix` accepts a bare numeric address,
  a slash and an ASCII decimal length without signs, whitespace or leading
  zeroes except the single digit zero. It normalizes host bits as `prefix`
  does. For example, `192.0.2.129/25` has network address `192.0.2.128`.
  Malformed input fails with `Error.InvalidPrefix`.
- `write_prefix(range: Prefix, out: mut []u8) -> Error!usize` writes the
  canonical bare network address, a slash and the decimal bit count with
  no leading zeroes. It returns the number of ASCII bytes written. For
  example, parsing `192.0.2.129/25` and writing it yields `192.0.2.128/25`.
  IPv4 needs at most 18 bytes and IPv6 at most 43. No terminator is
  appended and the remaining bytes stay unchanged. An invalid length or
  nonzero host bits fail with `Error.InvalidPrefix` before the capacity
  check. A short buffer fails with `Error.NoRoom`. Neither failure modifies
  the buffer.
- `contains(range: Prefix, address: Address) -> bool` compares the family
  and the specified leading bits. A zero-length prefix matches every
  address of its own family. Full-width prefixes match one address.
  IPv4-mapped addresses remain IPv6. A manually constructed prefix with
  an invalid length or nonzero host bits matches nothing.

`EndpointRange { addresses: Prefix, first: u16, last: u16 }` describes
the numeric endpoints in that prefix whose ports lie in the inclusive
interval from `first` to `last`. Port zero is an ordinary number.
A reversed interval or invalid prefix describes the empty set.

- `contains_endpoint(range, endpoint)` checks both the address and the port.
- `intersection(a, b)` returns `option.Option(EndpointRange)`. For overlapping
  ranges the value uses the more specific prefix and the shared port interval.
  Disjoint families, prefixes or port intervals yield `None`.

Both operations are pure. An endpoint range grants no network access.


`Endpoint` is a copyable enum with variants `IPv4(IPv4Endpoint)` and
`IPv6(IPv6Endpoint)`. All address and endpoint types implement `Equal`.
Equality compares the family, address octets and, for endpoints, the port.
An IPv4-mapped IPv6 address keeps its IPv6 family.

- `parse_endpoint(data: []u8) -> Error!Endpoint` selects the IPv6 parser
  when the first byte is `[` and the IPv4 parser otherwise. It propagates
  the selected parser's errors without retrying another family.
- `write_endpoint(endpoint: Endpoint, out: mut []u8) -> Error!usize` uses
  the corresponding text writer and its buffer rules.
- `encode_endpoint(endpoint: Endpoint, out: mut []u8) -> Error!usize`
  writes the corresponding six or eighteen wire bytes and returns the
  byte count. It leaves any suffix unchanged. A short buffer fails with
  `Error.NoRoom` without modifying any bytes.
- `decode_endpoint(data: []u8) -> Error!Endpoint` decodes exactly six
  bytes as IPv4 or exactly eighteen as IPv6. Other lengths fail with
  `Error.InvalidEncoding`. The caller supplies one complete wire value.
  There is no family byte or length prefix.

These functions allocate no storage, retain no view into their inputs and
have the same behavior on every backend. To transfer bytes on a preconnected
stream, obtain the separate host grant required by `core:net`.

### Views (`core:views`)

- `chunks(values, size)` is a value that `for` walks, bound to a name first (a
  call in the `for` head is E390). Each piece is a view of `values` of `size`
  elements, except the last, which is shorter when `size` does not divide the
  length. An empty slice has no pieces and any `size` up to the largest
  `usize` is valid. `size` 0 traps (R010) at the call, whatever the length.
  Nothing is allocated or copied. The pieces are views of `values`, so they
  cannot be returned from the function that owns the data (E171) and the data
  cannot be written while the value is live (E715). Elements that own storage
  are not accepted: a view of them cannot be stored in the record (E120).

- `split_mut(T, mut items, middle)` returns a `Split(T)` with two disjoint
  mutable slices. The left part ends just before `middle` and the right
  part starts there. Either part may be empty. A midpoint greater than
  `items.len` traps with R004. The two slices borrow the original storage.

- `leading_run(values)` returns the run at the start of a `[]u8`: its first
  byte and the equal bytes that follow it without a gap. It is empty only for
  empty `values`, and it never traps. The run is a read-only view that keeps
  the origin of `values`. Nothing is allocated or copied, and
  `values[run.len..]` is what follows. A run of one of several bytes is
  `bytes.while_any` of `core:bytes`.

```crk test
import "core:views"

test "the marks of a fence" {
    let line: []u8 = "~~~~ crk"
    let marks = views.leading_run(line)
    assert_equal(marks.len, 4)
    assert(line[marks.len..] == " crk")
    assert_equal(views.leading_run(line[0..0]).len, 0)
}

test "splitting at the end" {
    mut values = [2]i64 { 1, 2 }
    mut parts = views.split_mut(i64, mut values[0..], 2)
    assert_equal(parts.right.len, 0)
    parts.left[1] = 9
    assert_equal(values[1], 9)
}

test "splitting past the end" traps index_out_of_bounds {
    mut values = [2]i64 { 1, 2 }
    mut parts = views.split_mut(i64, mut values[0..], 3)
    print(parts.left.len)
}
```

### Field alignment

`align(N) name: T` in a record (`type` or `extern "C" type`) starts the field
at a multiple of N bytes. N is an integer literal, a power of two from 1 to
4096 (one page); anything else is **E350**, and so is `align` on a context
field. The record's alignment is the largest of its fields', and its size a
multiple of it, so `type Padded { align(128) value: u64 }` takes 128 bytes on
every target, and two `Padded` fields of one record never share a 128-byte
block: the separation that adjacent-line prefetchers need, not only one cache
line. N raises alignment and never lowers it: `align(4) x: u64` stays 8-aligned,
since a misaligned field is the hazard that rules out packed records. A field
named `align` is still written `align: T`.

- Locals, parameters, fixed arrays and fields of such a type are placed at
  their alignment on all four backends: the C compiler does it for native and
  Clang Wasm (`_Alignas`), Direct Wasm aligns the function frame, and the
  interpreter gives a `ptr.of` place of such a field an address that is a
  multiple of N.
- Heap storage of such a type starts at its alignment too: the elements of a
  `Buffer` (and so of any collection) and the environment of an escaping
  closure. Every allocator returns 16-byte-aligned blocks, so a type aligned to
  N above 16 asks for a block N bytes longer and starts at the next multiple of
  N in it. Arena budgets, `--memory-limit` and allocator providers count those
  bytes; a provider sees a 16-byte-aligned request.
- `c.size_of` and `c.align_of` of an `extern "C" type` count the alignment.
  `module.h` spells it `CRANK_ALIGNAS(N)` (`_Alignas` in C, `alignas` in C++)
  and asserts the size and alignment of such a struct in both languages.

## Ownership

Copyable `Buffer(T)` storage admits numeric scalars, bool, `str`,
fixed arrays, ordinary records and copyable enums recursively containing only these types.
A `str` is stored like a number: its bytes are static, so the copy borrows nothing.
Slices, errors, contexts, unresolved generic types and owning
elements are excluded from this copyable subset, including inside zero-length arrays.
Reserved buffers admit finite compositions of these scalar types, fixed arrays,
ordinary records, enums and nested `Buffer` elements, including owning enum payloads
and buffers of buffers. Views, error unions, contexts, ByteBuilder and recursive
nominal types remain excluded from element storage. Fixed arrays, records and enums
containing buffers are owners too. Plain values copy; owners move. A transfer of a named
owner requires `move name`; freshly constructed owning values transfer directly.
`move name` on a complete copyable local copies its value and leaves the source live,
including after generic specialization. Copyable aggregates retain independent value semantics.
Consumed parameters own their values; slice parameters and mutable parameters
borrow. A borrowed parameter cannot be moved out.

An owning field of a record, reached from a live local, a mutable parameter or
a mutable alias, possibly through buffer elements (`h.bytes = move fresh`,
`rows[i].bytes = try fill(n)`), may be replaced with `=`. The right-hand side
is evaluated first, so a failing `try` leaves the record intact; then the old
owner is destroyed exactly once and the new one is stored. The new owner must be
fresh or moved.

A `mut` local that owns storage gets another value in the same way
(`name = try clone(mut heap, other)`): the right-hand side runs first, a `try`
that fails there leaves the old value (unless the right side moved it), and the old
value is destroyed exactly once before the new one is stored. The right-hand side may read the old value or
move it (`list = grown(move list)`). After a move the name is empty: nothing is
destroyed, and the name is live again, also inside a loop. A name moved on only
one of two paths may get a value too, unless its type has a `Cleanup` impl or must
be consumed; those need the same state on every path (E332, E331, see "Infallible
destruction" and "Values that must be consumed"). A view of the old value may not be
used afterwards (E172), and a task that has it on loan must be joined first (E172).
A pending deferred call that borrows the name reads the value it holds at the exit; a name that
one takes (`defer end(move name)`) cannot get another value (E160). An arena
itself cannot be replaced, since other owners may take their storage from it (E160).

Replacing a whole owner through a `mut` parameter, a mutable alias or an element, or
a field through a read-only place or view, stays rejected (E160/E110). When the
place may hold Arena-backed storage, the destruction is a use of every Arena the old
owner may come from: each local one must still be live at the assignment (E172).

One field may be moved out of a record that ends there: `return move p.items`,
`let items = move p.items` or `mut items = move p.items`, always as the whole value of the
statement. It means `let P { items: taken, ... } = move p` followed by the statement
with `move taken`. So `p` must be a local or an owned parameter of a record type without a
`Cleanup` impl of its own (E332) and without fields that are private to another module
(E206); a pending deferred call may not use it (E160), and using it afterwards is E160 as after
`move p`. The other owning fields are destroyed at once, in reverse declaration order,
before the statement finishes and so before deferred calls and other locals; one
that must be consumed is E331. A field of a field, of an element or of a borrowed record, and
`move p.items` as an argument or inside a larger expression, stay E160.

No other partial moves, no implicit owner duplication, no
slices stored in arrays, buffers or contexts, or owning contexts.
Owning-element iteration is limited to the scoped read-only buffer aliases described
below. A bare slice result is read-only. Writable slices can be returned
as fields of a record under the origin rules below. A function result may be a
fallible view `E![]T` (as `E!ref T`), or `E!Record` or `E!Enum` whose views are all
read-only: the success value follows the origin rules of the bare `[]T` or
record, and `try` and every form of `catch` keep those origins, a fallback
adding its own. A fallback may not view a temporary it makes, which ends with
the fallback (E171). A `let` may hold such a result, which pins its origins while it
is live (E172, E715); a `mut` local is E170, and parameters, fields and elements
of these types stay E120 or E713 (docs/reference/stored-views.md, slice 4).
Every constructor below takes its storage from the allocator it names:
`mut heap` after `mut heap = system_allocator()`, a `mut` arena, or a parameter
`allocator: mut Allocator` (see [Borrowed allocator authority](#borrowed-allocator-authority)).
A call that names none is E108.

`clone(mut allocator, source)` explicitly allocates an independent owner of copyable elements
and returns `mem.Error!Buffer(T)`. The source is a `Buffer(T)` or a `[]T`, so
`clone(mut allocator, line[2..9])` keeps a part of a longer one; its elements may not own
storage (E122). A string literal stands for its bytes, as in `clone(mut allocator, "main")`;
an array or a `str` variable needs `view(value)`.

`clone`, `==`, `!=` and `assert_equal` only read their operands, so an operand may be a
`Buffer(T)`, a `[]T` or an array behind a `ref` or inside an owning element:
`clone(mut allocator, word.text)`, `words[0].text == "x"`. It is read in place, as
`view(word.text)`. `assert_equal` compares storage of different kinds as `==` does: an
array, a `Buffer(T)` and a `[]T` element by element, and a string literal with bytes on either side.

`buffer(T, mut allocator, count)` is a numeric-only zero constructor.
`buffer.fill(mut allocator, count: usize, value: T) -> mem.Error!Buffer(T)` infers `T`
from its initializer.
It evaluates and captures count before evaluating value exactly once, including
for zero or oversized counts. Error propagation from count skips value; an error
from value precedes allocation or size failure. Each stored element and cloned
buffer has independent value semantics. No default or all-zero aggregate value
is assumed. Allocation checks use the target's padded physical element stride,
including the sentinels for empty records and zero-length arrays, and compare
count against the allocation limit divided by stride before multiplication.
Zero count has no backing allocation on the system heap; an arena charges its
header, so that a later growth stays in that arena. Oversize, overflow and unavailable storage
fail with `OutOfMemory`. See [construction contract](docs/reference/buffer-foundation.md).

Storage element height is bounded at 64 child edges. Scalars, bool, empty records
and all-unit enums have height zero; each record field, non-unit enum payload,
array element and Buffer element adds one edge. Zero-length arrays still validate
and count their element. The outer queried Buffer is not counted. Exceeding this
bound reports E183 independently of declaration or query order. The existing
64-level whole-layout limit for generic data also applies: a maximally deep element
accepted by `buffer.reserve` may not fit inside the additional `List(T)` wrapper.
See [nested storage admission](docs/reference/operational-contract.md#8-nested-storage-admission).

`buffer.reserve(Item, mut allocator, capacity: usize) -> mem.Error!Buffer(Item)`
creates an empty buffer of any admitted storage element with explicitly reserved capacity. Positive capacity owns backing storage even
at length zero; zero capacity does not allocate on the system heap. The same stride and allocation
limit checks apply. `buffer.push(mut items, item) -> mem.Error!void` captures the destination
place before evaluating the item once. The item may change `items` only in an
inner call, and only where `items` is a name or a field path (see the arguments of a call). Named owning items require `move`; copyable items copy. Success transfers the complete item and
increments length. Argument propagation occurs before push.

A known result type can supply the element type to `buffer.reserve`.
For example, `mut bytes: Buffer(u8) = try buffer.reserve(mut heap, 16)`
has the same allocation, ownership and error behavior as writing `u8`
explicitly. The allocator and capacity are always explicit. Neither
argument determines the element type.

`buffer.push`, `buffer.append` and `buffer.extend` grow a full buffer by one rule. The new
capacity is double the old one, at most the 64 MiB limit, or what is needed if that is more.
When the allocator refuses that much, exactly what is needed is tried once. When that is refused
too, the call fails with `OutOfMemory`, the buffer is unchanged and a push destroys the offered
item. In an arena the old storage stays in use until the arena is reset, so reserve what you
need there. A program that must not grow a buffer tests `items.len < buffer.capacity(items)` first.

Cleanup destroys committed elements in ascending order, then releases backing.
Owning-element projections support scalar reads and explicit call-scoped mutable
arguments, including fields and inner buffers. Direct move or assignment of an owning projection, owning-element views and
owning-element clone remain rejected. Indexed ownership transfer is provided
only by the checked primitives below.
Scoped read-only iteration is supported as described below. Every buffer descriptor
stores data, length and capacity; slice descriptors remain data and length. Legacy
constructors, clone, input reads and ByteBuilder finish publish capacity equal to length.
ByteBuilder finish still transfers its allocation without copying. This is an internal
layout migration; the public scalar ABI is unchanged. See the
[owning-buffer contract](docs/reference/owning-buffer-test-contract.md).

`buffer.pop(mut items) -> mem.PopError!Item` returns the last initialized element, disarms its
slot and shrinks length without releasing backing; empty fails with `BufferEmpty`
and retains the reservation. `buffer.grow(mut items, min_capacity) -> mem.Error!void`
captures the exclusive destination before evaluating capacity once. Requests at
or below capacity are no-ops. Larger requests allocate a new slab while the old
one is live, relocate only the committed prefix, publish the descriptor and
raw-release the old slab without destroying children. Failed allocation preserves
the entire collection. These operations apply to all admitted buffer elements, retain existing borrow rules and are unavailable in freestanding builds.

For copyable elements three operations change many at once, each with its operands evaluated once
from left to right. `buffer.append(mut items, source) -> mem.Error!void` adds the elements of a slice.
`buffer.extend(mut items, count: usize, value) -> mem.Error!void` adds `count` elements, each `value`.
`buffer.truncate(mut items, length: usize)` keeps the first `length` elements and all the storage;
a length above `items.len` traps (R004). So `buffer.truncate(mut items, 0)` empties a buffer for the
next round, and reading into a buffer is extend, read into `mut items[start..items.len]`, truncate to
what arrived. A buffer of owning elements is emptied with `buffer.pop` (E122 otherwise).

`buffer.replace(mut items, index: usize, item: Item) -> Item` captures the
exclusive destination, evaluates the index and offered item once from left to
right, then checks the index against the initialized length. A later operand's
language error propagates before this bounds check. An out-of-range index traps
(R004 in the interpreter), including spare-capacity indices and wide indices
before target-address narrowing. Success transfers the old slot to the result,
installs the offered value without destroying the transferred old value, and
leaves length and capacity unchanged. Named owning items require `move`;
copyable values copy. The commit does not allocate or call guest code.

`buffer.swap_remove(mut items, index: usize) -> Item` captures the destination
and index once, checks the same bounds, then returns the selected element. If it
is not the last element, the last element fills its slot. The vacated tail is
disarmed and length decreases by one; capacity is retained. It does not preserve
order. Both results follow ordinary owner cleanup, including ignored results,
argument errors and returns. Neither operation creates a hole in the live prefix.
They use the existing trap mechanism; they do not introduce trap unwinding.

`buffer.swap(mut items, a: usize, b: usize)` exchanges two elements in place.
It captures the destination, evaluates `a` then `b`, checks both against the
initialized length (R004) and changes nothing when either is outside. Equal
indices are allowed. No element is copied, dropped or allocated, so it also
reorders elements that own storage, which a mutable slice cannot reach (E172).
An index may be a settled read of the buffer: `buffer.swap(mut items, 0, items.len - 1)`.

`buffer.pop` remains the recoverable empty-buffer operation.

`buffer.capacity(items) -> usize` reads the reserved element count of an
supported buffer. It evaluates its operand once, borrows it for
the read, and follows existing alias and temporary cleanup rules. This count
includes initialized slots and spare slots. Allocator rounding does not change
it. Pop leaves capacity unchanged. The query is unavailable in freestanding
builds.

The `core.owned_list` library doubles a full list's capacity when the larger
request is representable and exceeds the exact minimum. If the larger request
fails, it tries the exact minimum once. Repeated exact fallback can relocate a
quadratic number of elements. Append consumes an offered owner at call time and
copies a copyable item. If growth ultimately fails, the list survives and the call
destroys an offered owner.

The ownership checker tracks live/moved states and conservatively joins branches.
Only a branch whose end can be reached takes part in the join: what a branch moves
before it leaves on every path (`return`, `fail`, `break`, `continue`, or an endless
loop without a reachable `break`) stays usable after the branch. A loop may move an
owner declared outside it only on a path that leaves the loop. A move that a later
iteration could follow, in the condition, or before a `continue` or the end of the
body, is E160. After the loop, an owner moved before one of its `break`s is possibly
moved. A local that was moved before a loop and gets a value in it is possibly
moved after the loop as well. Moves cannot invalidate a pending deferred
use, an earlier operand/argument, or an active assignment destination. The analysis
may reject valid programs whose safety requires path-sensitive reasoning.

Call-scoped `mut items[index].field` captures the place and checks the index once
against length. The whole transitive root stays exclusive through later argument
evaluation and the call; disjoint indices are conservatively overlapping.
Two subslices of one named base, including
view fields in a record, may coexist if the end of one is provably at most
the start of the other. The checker accepts checked affine bounds over
integer literals, immutable integer bindings and the base's own length.
It supports addition, subtraction, negation and constant multiplication.
A quotient is accepted only when its divisor is literal arithmetic with a
positive value that divides the constant and every coefficient of the
dividend: `(2 * k + 4) / 2` is `k + 2`. Any other quotient, such as
`k / 2`, `(2 * k + 1) / 2` or a division by a name, takes the whole-root
loan. Within its proof budget it minimizes the endpoint difference over the full
integer range of each symbol. Inside either branch of an `if` comparing
two immutable integers with `<`, `<=`, `>` or `>=`, the checker may
use the ordering established on that branch. Each operand may include a
checked constant displacement from one immutable integer. Equality on
the true edge of `==` or the false edge of `!=` supplies both directions
when the displacements match. Only nonnegative separations contribute
facts. Logical negation exchanges the two edges. For example, `i < j`
proves `i + 1 <= j` for checked endpoints. The fact applies to those
bindings only and expires at the end of the branch. Direct `let` copies
of the same immutable integer share its value for this proof. Up to 32
active ordering facts may compose across nested guards, the true branch
of `and` and the false branch of `or`. Each strict step contributes one
unit of separation, so `a < b and b < c` proves `a + 2 <= c`.
Bounds and arithmetic still execute in source
order and can trap. A proof for one binding leaves loans through other
bindings of the same storage in force. See [stored views](docs/reference/stored-views.md).
A callee
cannot move or replace a borrowed owning field. For a deferred call, lexical binding
identities are retained at registration, but place, index and bounds evaluate at
cleanup against the current backing. Intervening growth is allowed; moving a root
with a pending deferred use is rejected. A shortened prefix can therefore trap at
cleanup. See [operational contract](docs/reference/operational-contract.md).

## Constants and type aliases

`const NAME: T = expression` declares an immutable module constant. `T` is an
integer type or `bool` (text, records and arrays follow below); the initialiser uses literals, other constants and
arithmetic, folded by the compiler with checked semantics, so a constant never
fails at run time and emits no initialiser code. A reference reads as a literal
of that value with the declared type `T` (so `let x = BIG` has type `T`, and
a use where another type is expected is E103), and an integer constant,
local or imported, is usable as an array length. A minus and its
literal are one number, so the lowest value of a type is a constant
(`const M: i32 = -2147483648`). Constants and aliases are private to their module
unless declared with `pub` (`export` is E002 here); an importer names them in a selective import
or reads them through the module's namespace (`limits.MAX`, also as an array
length: `[limits.MAX]u8`; `limits.Row` for an alias), like any other export.
Both forms emit the same code. A name the module does not export is E204, an
array length that names another kind of export is E705, and one that is no
compile-time value (`[x.len]u8`) is E180. An initialiser may read
the module's own constants and the exported constants it imports, by name or
through a namespace (`const NEXT: i32 = BASE + 1`, `limits.MAX * 2`); a
private constant of another module is not visible (E204 in an import, E705 as
a bare name), and the imported value obeys the same range and type rules as a
local one. Modules are folded in import order, so a cycle of constants is E707
and names the cycle (`A -> B -> A`); one that crosses modules is the import
cycle E201. Errors: E705 initialiser or type
not constant, E706 overflow, division by zero or shift out of range, E707 cycle,
E708 owning or capability type. A parameter, `let`, destructuring, `for` or
match binding of the same name shadows a local or imported constant for the
rest of its scope.

A constant may also be a fixed-length array of an integer type or `bool`,
written with an array initialiser: `const POW5: [4]u64 = [4]u64 { 1, 5, 25, 125 }`.
Each element folds like a scalar constant. The table is read-only static data
built once by the compiler (C `static const` storage natively and under Clang
Wasm, a data segment in Direct Wasm, one shared tuple in the interpreter), so
a reference never rebuilds it. `POW5[i]` is a load with the usual bounds rule:
it traps when `i` is out of range and needs no check when the index is proven
in range. A table can be copied into a local, passed as a read-only `[]T` view
and exported. `POW5[1..3]` is a view of static data: it can be bound, stored in a
view field, returned and passed to a task. Writing through a table is E110, and using it where an integer
constant is required (an array length, another constant's initialiser) is E705.

A constant may be a `str` or a `[]u8` written as a string literal, and reads as
that literal: `const TITLE: str = "limits"`.

A constant may also be a record, an enum value, or a fixed-length array of these,
of text or of arrays: `const FIELDS: [2]Field = [2]Field { Field { name: "port",
low: 1, high: 65535 }, HOST }`. The initialiser has the types and errors of the same
expression in a function (E102, E103); each leaf is an integer, `bool` or string
literal, constant arithmetic or another constant, else E705. It is read-only static
data as above: `FIELDS[i].low` is a load, and no code builds a row. `FIELDS[i]`, a
`for` element and a whole constant copied into a local are ordinary values. The bytes
of a `[]u8` in it are static, so a view of them may be returned. So may
`FIELDS[i].cells[0..2]`, which points into the table, but not a view of an array in a
`for` element or another copy (E171); an array whose
elements hold views is read only through `FIELDS[i]`, `FIELDS.len` or a `for` loop
(E713). No `mut` access reaches a constant (E110, E122, E245). A type that owns
storage, implements `Cleanup`, or is a context or capability is E708 at any depth:
every read would make another owner.

`type Name = Existing` is a transparent alias: it introduces no new type
identity and is substituted wherever it is named. A cyclic alias is E709.

### Distinct types

`distinct type Name = Base` declares a nominal type with the layout of
`Base` (docs/design/distinct-types-design.md). `distinct` is a keyword only
before `type`. `Name` and `Base` never convert implicitly: a mismatch
at an argument, return, field, binding, element, `catch` fallback or
success wrapping is E400, as is a literal given type `Name`, an `as` cast
to or from `Name`, a record literal `Name { ... }`, and any mix of two
distinct types over one base. The only conversions are three operations
qualified by the type name:

- `Name.wrap(v)` takes a `Base` and returns a `Name`;
- `Name.unwrap(x)` takes a `Name` and returns its `Base`;
- `Name.base(ref x)` borrows `x` read-only as `ref Base`.

They are private to the declaring module unless an exported declaration
lists them: `pub distinct type Name = Base { wrap, unwrap, base }`.
Listing `unwrap` also exports `base`. A call of an operation the module
does not export is E401. A list on a declaration that is not exported, an
unknown name in it, or `base_mut` is E403. The base may not be a view or
`str`, an error union, a borrow, a function, a context or a capability
token (E402); a cycle through bases is E709, as for aliases. Generic
distinct types are not supported yet (E402).

A distinct value inherits no operation of its base: arithmetic, bitwise,
ordering, `==`, indexing, ranges, `for` iteration, `match` and the `int` and
`float` builtins are E404. So is a call that makes a copy of a generic function
which calculates with a type parameter that stands for the distinct type.
Printing it or comparing it with `assert_equal` is E405. Copying and
ownership follow the base, so a distinct type over `Buffer(u8)` is an owner
with the buffer's cleanup. A distinct type over a number is admitted where
the number is. `buffer(Name, mut allocator, n)` makes `n` values without a
`wrap`, so it is E401 where `Name.wrap` is, and E404 through the type
parameter of a generic function.

The checker erases every distinct type to its base before IR lowering, and
each operation lowers to its operand, so all four backends see the base
type and its calling convention: a distinct `u64` stays a scalar in Direct
Wasm. A program without a `distinct` declaration is unchanged.

## Enums and exhaustive matching

An enum declares one or more distinct variants, each with no payload, one typed
payload, or named fields. Use another enum payload and a nested match for further
variant selection. Generic enums are described under generic data.
Payloads must have runtime value types: slices, `void`, and `Type` cannot be stored.
Value-recursive layouts, including cycles through records and arrays, are rejected.

```crk test
enum Message { Empty, Count(i32), Bytes(Buffer(u8)) }

fn size(message: Message) -> usize {
    match move message {
        Message.Empty { return 0 }
        Message.Count(_) { return 0 }
        Message.Bytes(bytes) { return bytes.len }
    }
}
```

Constructors are `Message.Empty` and `Message.Bytes(value)`. A variant without a
payload is written without parentheses in declarations and patterns and when it is
built; `Message.Empty()` is E190, and `print` writes `Message.Empty`. Naming a
variant that has a payload or named fields without them is E190 and says what is missing.

**Named fields.** `Rect { w: i32, h: i32 }` declares a variant with named
fields and `Shape.Rect { w: 3, h: 4 }` constructs it, naming every field once
(E103). The payload is one record with those fields in declaration order: the
layout, the emitted code and printing are those of `Rect(Rect)` over a separate
`type Rect { w: i32, h: i32 }`, but that record has no name in source, so the
variant is the only way to build it; a diagnostic calls its type `Shape.Rect`,
or `Slot(i32).Full` for a generic enum. Fields cannot be `private` (E206); they
may be read-only views (below), and a variant without fields is declared without braces (E190).

A match arm names the fields: `Shape.Rect { w, h: height } { ... }` binds `w`
and `height`. `field: name` is the pattern of the destructuring `let`, and
`field` alone is short for `field: field` in both. Every field is written
exactly once, in any order: an unknown or missing field is E752 and a field
written twice is E753. In an arm `field: _` ignores a field, so adding a field
to a variant stays an error at each pattern until it is handled; there is no
"rest" form. A field pattern binds names only (E703). The bindings follow the
payload rules below: in a consuming match every owning field transfers once and
an ignored one is destroyed at once, and in `match borrow` each is an immutable
alias. Taking a borrowed value apart, with `match move` or a destructuring
`let`, is E754. `Shape.Rect(r)` still binds the whole payload, whose fields
are read as `r.w`, and `Shape.Rect(_)` ignores it. A consuming arm destroys what
it ignores before its body runs: a payload under `(_)`, a field under `_`, and
under the wildcard `_ { ... }` whatever the variant holds.

`match` is a statement and evaluates its scrutinee exactly once. Every variant of
that enum must appear exactly once, qualified by its enum name. Missing, duplicate,
and foreign variants are errors, unless a single final wildcard arm `_ { ... }`
covers the variants not named (E700 when it is repeated or not last, and when
every variant already has an arm); a match without it stays exhaustive, so
adding a variant is still an error there.

One arm may name several variants, each written in full with its own pattern:
`Op.Add, Op.Sub { ... }`, or `Token.Name { at, size: _ }, Token.Mark { mark: _, at } { ... }`.
Every pattern of the arm binds the same names with the same types. The order and
the place of the fields may differ, `field: name` makes names equal, and `field: _`
or `(_)` drops what the others do not have. A name that one pattern lacks, or binds
with another type, is E190 at that pattern. The variants belong to the matched enum
(E190), and each still appears once in the whole match (E191), so such an arm keeps
the match exhaustive, unlike `_`. A nested variant pattern needs an arm of its own
(E190). The body is compiled once, and it sees one set of names: they are declared in
the field order of the first variant. In a consuming match, what the pattern of the
present variant drops is destroyed first, in reverse field order, and then the names own
the rest; so names that end together end in the reverse order of the first pattern,
whichever variant was there. A view that a name binds borrows what the matched value borrows.

```crk test
type Lease { id: i32, data: Buffer(u8) }
enum Job { Read { lease: Lease, at: u32 }, Write { at: u32, text: Buffer(u8), lease: Lease }, Idle }

fn release(job: Job) -> i32 {
    match move job {
        Job.Read { lease, at: _ }, Job.Write { at: _, text: _, lease } { return lease.id }
        Job.Idle { return 0 }
    }
}
```

In an arm, `{ name },` before another variant is a pattern, not a body.

A match on an integer or `bool` scrutinee takes literal arms and inclusive
integer ranges (`48..=57`, or `'0'..='9'`), tested in source order; one arm may
list several of them, as in `'a'..='f', 'A'..='F' { ... }`. Literals and ranges must have the
scrutinee type, be non-empty, lie inside its range and not overlap, also within
one arm (E701), and must cover the type unless `_` is present (E702); `_` after
arms that cover the type is E700. Other scrutinee types are rejected (E704).

**Text.** A match on a `str` or a `[]u8` takes strings as arms, and one arm may list
several:

```crk test
enum Option { Count, Name, Rest, Unknown }

fn option(word: str) -> Option {
    match word {
        "--count", "-c" { return Option.Count }
        "--name", "-n" { return Option.Name }
        "" { return Option.Rest }
        _ { return Option.Unknown }
    }
}

test "strings as arms" {
    assert_equal(option("-n"), Option.Name)
    assert_equal(option("-N"), Option.Unknown)
}
```

- Texts compare as `==` does, byte by byte: case counts, and nothing is normalised.
- `_` is required (E702) and comes last (E700). A text has one arm at most (E701), also when
  it is written with other escapes, so the order of the arms has no meaning.
- Strings do not mix with numbers, ranges or variants, and take no range (E701). An arm is a
  literal, not a named constant.
- The value is evaluated once, and nothing is allocated. It is read only until an arm is
  chosen, so an arm may change or move what the text was read from.
- An array, a `Buffer(u8)` or a `text.Text` is not matched itself (E704): write
  `match view(b)` or `match text.as_bytes(t)`. A string for a value of any other type is E701.

A payload pattern may itself be a variant pattern, recursively. For example,
`Page.Entry(Row.Data(Cell.Number(n)))` binds a payload and
`Page.Entry(Row.Data(Cell.Text { bytes, id: n }))` binds named fields.
Each common variant prefix shares one tag test, even across nonadjacent arms.
Each level must cover its variants. E192 identifies the path and the missing
inner variants. A final `_` covers omitted variants at any depth and is
unreachable only when all paths are covered. A whole-payload arm and a
nested arm for the same variant overlap (E191). Within a named field pattern,
each field still binds a name or is ignored (E703 for a nested test there).

A consuming match transfers each selected payload once to the next tag test.
A borrowed match keeps the entire path borrowed. The final bindings have the
same ownership, cleanup and duplicate-name rules as a separate inner match.
There are no guards or match expressions. An exhaustive match whose every arm provably
returns satisfies the enclosing function's return requirement.

An enum copies by value only if none of its payload types contains an owner.
Otherwise the entire enum type is move-only, even when its active variant has no
owning payload. A consuming match of a named owning enum requires `match move value` and
consumes that binding. Fresh owning expressions may be matched directly. There is
also a non-consuming `match borrow PLACE`; a borrowed mutable parameter still
cannot be consumed.

In a consuming match, a payload pattern binds an immutable local scoped to its arm. An owning payload
transfers once into that local and follows the ordinary move and cleanup rules.
Use `_` to ignore the payload without creating a binding; automatic cleanup still
applies to any owner. Direct payload field access is prohibited. A view into an
arm's local payload cannot escape the function. Return, `try`, break, continue,
and deferred calls retain the existing cleanup and origin rules.

A payload or a named field may be a read-only view `[]T`, and a payload may be a
record whose view fields are all read-only. The enum borrows what the payload it
was built with borrows, and the names an arm binds borrow the same: while one of
them is live the storage is not written, moved or released (E172, E715), and it
is returned only when it borrows read-only slice or `ref` parameters (E171). Such
an enum owns nothing (E713); a `mut` local of it is not rebound to other storage
(E245) (docs/reference/stored-views.md, slice 5).

A field or a payload may hold any record or enum whose views are all read-only, at
any depth. The outer value borrows what its parts were built from, and every rule
for a view-carrying record holds for it. Such a field may be assigned a value that
borrows nothing but static bytes and storage the outer value borrows already; if the
value is reached through a `mut` parameter, or borrows one, only static bytes (E245).
The value's own storage, its inline arrays and the buffers of its parts, is never among
what it borrows (E245). A value whose `Cleanup` can read a view uses that view until it is
destroyed, on every path and after the deferred calls of its block: the storage is not
written, moved or released before (E715), nor before the end of the statement for a
temporary, nor by a deferred call while the value waits for a later part of its
expression that fails (E172). A mutable alias keeps the value it points into alive until its last use.
It is stored in no array, buffer, context or closure, and a record with a `mut []T`
field in no other value (E713, E122) (docs/reference/stored-views.md, slice 7).

A record field may be a shared reference, `item: ref T`, to a storable
`T` that holds no view and no reference. The field is filled with `ref place` when the
record is made, as in `Run { machine: ref m, options: ref o }`: a bare name, a temporary
and a constant are refused, and the help shows the form (E714). It is fixed from then on
(E245). The record is view-carrying and every rule above holds for it. It borrows each
place its fields name as a whole: while the record is live, and while a reference, a view
or a part taken out of it is live, also by a pattern, the place is not written, moved,
replaced or lent `mut` (E715, E172, E112). It is returned only when it borrows `ref` and
read-only slice parameters (E713), tasks may read through it, and nothing is written,
moved or lent `mut` through the field. A call whose result holds a reference borrows
every `ref` argument, also a number or a `bool`, which such a parameter takes by address.
The record is no enum payload and no type argument, also not through a record that holds
it, an alias, a distinct type or an inferred type argument (E172): an optional reference
is not part of the language. A reference has no identity. The record is not printed
(E193); `==` needs an `Equal` impl written by hand (E223), which compares what the
references refer to; `impl Equal`, `Hash`, `Ordered` or `Describe` `from fields` is refused
for a record that reaches a reference (E237), and so are `assert_equal` and the built-in
`==` on it (E172). `mut` before a field type that is no view is an error (E172): only
`mut []T` and `mut dyn Trait` fields and the fields of a context are written through
(docs/reference/stored-views.md, "Reference fields").

`match borrow PLACE` requires a stable local/parameter or scoped alias, with
optional field/index projections. Its address and indices evaluate once. Calls,
move/try temporaries and ambient contexts cannot serve as borrow roots. `borrow`
is contextual: existing calls `match borrow(...)` and an enum variable used as
`match borrow { ... }` retain their ordinary meaning.

The active payload is an immutable non-owning alias for the arm. It never clears
the enum tag, transfers a payload or acquires a destruction obligation. The
original containing root is frozen against mutation and moves until the match
scope and its local defers finish. Numeric and bool reads/copies, copies of plain
aggregates (defined under borrowed references below), nested borrowed matching,
and read-only views of copyable inner arrays/buffers are supported. Extraction of
an aggregate that is not plain, mutable access and owner transfers through aliases
are rejected. A returned derived view must satisfy the existing origin rule: it may
originate only in a read-only slice or `ref` parameter, including a projected
enum payload. Views rooted in callee-local, by-value owned or mutable parameter
storage cannot escape through a helper or a return. See [borrowed access](docs/reference/borrowed-access-contract.md).

Read-only `for item in PLACE` over a supported owning-element buffer binds each
committed element as the same kind of scoped immutable alias. It visits only
`[0, len)` in ascending order, retaining the root through loop exits and deferred
cleanup. It does not create `[]owner`, copy elements or allow mutable iteration.
Existing copyable-element iteration retains its value semantics.

Equality compares the variant and then only its active payload, structurally.
Supported printing and destruction likewise inspect only the active variant.
`print` rejects error unions and any aggregate or enum type containing an error
union (`E193`), even if the active variant has no error payload. Match and handle
the error first, then print a supported value. Structural operations can traverse
contained arrays; there is no general constant-cost guarantee. The current C
backend represents an enum as a `uni_u32` tag plus a union of payloads. Tags are
1-based in declaration order; tag zero is an internal cleared/moved state, not a
source-level variant. This is an implementation layout, not a stable external enum
ABI or a promise of identical native/Wasm size and alignment. Public function
exports remain scalar-only.

## Read-only views and origins

`[]T` is a non-owning descriptor. Read-only slice parameters borrow caller storage
without copying its elements. `view(data)` borrows an array,
buffer, or slice. `data[start..end]` borrows a half-open range; both bounds are
required and must satisfy `0 <= start <= end <= data.len`, including empty ranges.
Invalid bounds trap. A local view is bound with `let`, or with `mut` when it moves on (below).

Slice elements may be admitted finite owning types. The descriptor never owns
its elements: read-only traversal aliases the original initialized elements,
and indexed owning projections cannot be copied or moved. Owning-element slices
cannot grant mutable access or be cloned into new owning storage. Computed slice
expressions are evaluated once for traversal. Their backing owners and child
allocation domains remain retained. See [owning slices](docs/reference/owning-slices.md).

A function may return `[]T` originating only from its read-only slice or `ref`
parameters. For a ref-backed result to be stored or returned, the caller must supply an
exact-type stable place, not a temporary expression or an argument adaptation. In
`show(rest(cursor(view(d.text))), grow(mut d))` the cursor is a temporary: its view may be used
within the statement, and it borrows `d` like the view it was made from (E172). Returned views retain
the caller storage and its allocation-domain dependencies.
The compiler infers a set of possible parameter origins, including across recursive
calls and branches. Calls substitute the actual backing bindings for those origins.
Every possible backing binding remains live while the view is live, including
through aliases, loops, and deferred calls. Mutation and ownership transfer of any
of those roots are rejected during that interval. No lifetime annotations are used.

A local `mut rest: []T` may be set again, as in `rest = rest[1..]`, in every block, loop
and match arm of its scope. **It borrows everything that the function ever sets it to, from
its declaration to its last use.** The order of the assignments does not matter: after
`mut best = a` and an `if` with `best = b`, `a` and `b` both stay lent as long as `best` is
used, also before the `if`. Writing, growing or moving a source meanwhile is E172, or E715
for a source that a live record borrows. Of a record only the fields that the view was set
to are lent, as for `let`.

- A source is declared in the block of the view or outside it. A view of storage from an
  inner block or of a loop's own local is E245.
- Through a `ref` field, as in `rest = run.machine.name[0..]`, the source is the machine: `run`
  may end before `rest`. A call that got `run` by address may show `run` itself.
- `mut` lets the variable show other bytes. It never lets them be written: `rest[0] = 1`,
  `fill(mut rest)`, `for mut x in rest` and `mut` captures are E110, also when the storage
  behind the view is `mut`. A copy, `let word = rest`, borrows what `rest` borrows.
- A `for` loop over the view and a task that got it keep the view they started with. A
  deferred call shows what the variable holds at the exit.
- It is returned when every source could be returned (E171 otherwise).
- Fields, elements, contexts, references and `E![]T` do not move on (E170, E245, E713). A
  `mut []T` **parameter** is the other thing: its elements may be written. Setting it
  again changes nothing for the caller.

A `ref` to an integer indexes as the integer it names.
A result/local `ref T` is a nonowning read-only reference to stable storable T.
`return ref place` captures the place once and transfers no ownership. Existing
`parameter: ref T` syntax continues to borrow a T for the call. A function may
return `ref T` or `E!ref T` from shared ref, immutable slice or borrowed-result
parameter origins. Mutable parameters, by-value owners and locals cannot back
an escaping result. Immutable `E!ref T` parameters may forward wrappers.

The complete error wrapper retains possible roots before success is inspected;
`try`, `catch` and helper summaries retain/union these roots. A borrowed success
is a pointer payload, never a copy of T. Reference locals are immutable; shared
copies keep the same roots. Projections and ref-parameter forwarding read the
pointee; scalar arithmetic/inspection can copy scalar values. Mutation and owner
transfer through a reference are rejected. Whole `E!ref T` printing and equality
are rejected; no pointer identity API is defined. Ordinary and generic records may
hold a shared reference in a field ("reference fields" above). References cannot be stored in
arrays, buffers or enum payloads or passed as generic storage
type arguments. Nested reference wrappers and public reference exports are excluded. A
function with exactly one `mut` parameter may return `E!mut T`: each return is
`return mut PLACE` rooted at that parameter (E393 otherwise, also for a second
`mut` parameter), and the result is a reference that its caller may write
through when bound with `let x = mut try f(mut c, ...)`, or with
`let x = mut f(mut c, ...) catch { ... }` whose handler leaves. While it is live the
argument is pinned as a view record pins a mut view: reads are allowed, a write or
a second `mut` lend is E715, and the pin ends at the result's last use. It cannot
be returned from a function that does not itself return `mut` (E171). A plain
`-> mut T` follows the same rule, bound as `let x = mut f(mut c, i)`
(docs/reference/iteration.md); an impl method returns `mut` exactly when its
trait method does (E397). The sole borrowed error payload is one `E!ref T` wrapper.
A bare reference extraction with no possible successful backing is conservatively
E171, even if a failure-only helper would always propagate an error.

A plain value may be copied out of a borrowed place: a `ref` parameter or
local, a place projected from one (`r.field`, `r[i]`, `r[id]` for a
`ref Slab(T)`), or a read-only alias. A type is plain when the storage
classifier (`buffer_element_kind`) gives it kind copy and the ownership
predicate (`owns_value`) is false: a numeric scalar, bool, `str`, `Id(T)`, or a fixed
array, record or enum built only from plain types. The definition is closed, so
a plain value reaches no `Buffer`, `Slab`, `ByteBuilder`, arena or allocator, no
view or reference, no error union or context. The copy is sound for two
reasons. No ownership is duplicated: a plain value holds no owner, so the copy
acquires no destruction obligation and the borrowed place keeps every one it
had. No borrow escapes: a plain value holds no view or reference, and a `str`
only points at static bytes, so the copy
has independent value semantics, carries no root of the borrowed place and may
be mutated, stored or returned without reaching it. An `Id(T)` copied this way
is a number with a type, not a pointer; indexing with it is checked unless the
slab brand proof covers it. Copying an owner, or an aggregate that contains
one, out of a borrowed place stays E122, as does any projection of an owning
buffer element that is not plain. A plain field of an owning element
(`rows[0].inner`) copies out like the same field read through a `for` alias
of that element. Through a mutable buffer place the field is also written in
place (`rows[0].count += 1`), so a group-by over `core.owned_list` needs one
key lookup per row; through a read-only place or a `for` alias assigning
stays E110.
Read-only `for` iteration over a borrowed collection of plain elements copies
each element out.

Views into locals, value/owning parameters, temporaries or contexts cannot
escape through a return. A mutable parameter may back a returned view only
in a record with writable slice fields, as described below. Local views of temporaries or contexts
are also rejected, and so is a view of an owned or inline field of a temporary record,
whatever the record's own views borrow. A view field may borrow static bytes or a named
slice or array binding, pinned while the record is live, including view fields of generic
records (docs/reference/stored-views.md; #122, #129). `Cursor(T)` in a generic body has the rules of an
ordinary view-carrying record. When its views are read-only it may be a `ref` parameter, a field, an
enum payload and the value of an error union; it is stored in no array, buffer or view (E713).

A function returning a record with a writable slice field, directly or as
the success value of `E!Record`, must have at least one `mut` parameter and
every `mut` parameter must be a slice (E713). A pending result may be bound
with `let` and pins all possible lenders. Taking the success value with
`try` or `catch` preserves these loans and a fallback contributes its own
possible lenders. The extracted record can be bound with `mut` to write
through its writable fields. Read-only fields may still borrow read-only
slice parameters. The caller must prove exclusive
access for every mutable argument (E112), even one used only for scratch.
Disjoint subslices of one root can satisfy this check. At construction, each
writable field must be disjoint from every other view field (E172), taking
any reassignment of the slice parameters into account. The caller pins all
possible result origins across all return paths until the record's last use
(E715). An argument used only for scratch contributes no result origin.

Setting a record with a `mut []T` field again, `w = Out { .. }`, may let `out` write what another field
showed before. A view, a `ref` or a task argument that was taken from a field of `w` earlier then borrows
all that `w` can show until its last use, so `w.out[0] = 1` is E172 meanwhile. One taken after it holds
its own field only.

A view value passed to a call, the left operand of any operator, or a view field of a literal keeps
its storage borrowed while the later arguments, the right operand or the later fields run (E172). A `mut []T` parameter may be
assigned other storage (`out = out[1..]`). It stays writable only when that storage is reached
through a mutable place: a view field without `mut` is read-only whatever holds it (E172), and a
record or enum that was ever assigned a literal may hold static bytes (E171). Bare slice views are still rejected
in buffer and array elements and error payloads. Analysis
is conservative at whole-binding granularity, including disjoint fields/indices;
it does not prove that a runtime condition selects only one of several origins.

## Evaluation and cleanup

Arguments, operands, and fields evaluate left to right. The base of an index or a range
is its first operand: a view gives its pointer and its length before the index expressions
run, so `b.data[next(mut b)]` reads the old view also when `next` replaces `b.data`, and
the open range `b.data[next(mut b)..]` ends where that view does. Assignment establishes its
destination before the right side; compound assignment also snapshots the left
value. The replacement of an owning field or local is the exception: its right side runs first.
When the destination is inside an element of a buffer or a slice, the right side may
read the root that holds it (`xs[0] = f(xs)`) but may not lend it `mut` or move it
(E172), whatever the operator: the call could move or release the element. Bind the
value with `let` first. A `mut []T` argument is allowed (`s[i] = f(mut s, i)`): the
callee writes elements, but cannot grow or release the storage behind them.
A local, an inline field or an inline array element has a fixed place, so
`p.n = f(mut p)` stays legal, and so does a `mut` lend of a disjoint field. Return values are captured before cleanup.

Owners are destroyed after their last statically established use, at a full
statement boundary within their declaring block. A live view extends every backing
owner's lifetime. Deferred uses retain owners until scope exit. Analysis is
conservative across branches and loops; this is not a guarantee of the earliest
possible release on every execution path. Unconsumed expression temporaries are
destroyed at the end of their full statement. Each `while` condition evaluation
has a separate temporary boundary: its boolean is captured, then its temporary
owners are destroyed before entering the body or exiting on false. Owners remain
registered during evaluation so `try` propagation can unwind them. Return, `try`, break, and continue
perform the corresponding exit cleanups.
Pending owning call arguments remain owned by the caller until all arguments have
evaluated; if a later argument propagates an error, earlier arguments are cleaned
up instead of leaking.

Deferred calls run in reverse order before destruction of owners retained to that exit. Names bind at
declaration; values are evaluated at scope exit. A deferred call may not write or move storage
that the code reached by that exit still views: what follows the block, the code after the loop
for `break`, the next step for `continue` (E172, E715). Deferred calls must return void,
and cannot use `try`. Runtime traps and process termination bypass guest owner cleanup and defers.
A trap during a defer stops the remaining cleanup. Use a fresh instance when complete reclamation after a trap is required;
stack reset on reentry does not reclaim abandoned owners.

A deferred call may take a complete local or owned parameter: `defer end(move x)`,
whether `x` owns storage, holds a host token or both. From that line to the end of the
block, `x` can be read, lent and changed, but not moved or replaced (E160). At
every exit of the block that follows the line the call takes the value `x` has then, in the place that the
call has among the deferred calls, and `x` is not destroyed again. An exit
before the line destroys `x` as usual. A call that is registered earlier runs later, so it cannot use `x`
(E160). What a view of `x` reaches may not be used after the call: not by the code after the
block, by a returned value, by a call registered earlier, or by a `Cleanup` that runs after the
deferred calls (E172, E715).

The block that holds the `defer` need not be the one that declares `x`. After that block `x` is
moved, as by an ordinary move at its end: a branch takes it on its own path only,
with E331 and E332 where the paths meet. A `defer` in a loop body cannot take an
`x` declared outside the loop, whatever leaves the loop (E160): each
iteration would take it again.

### Destruction order

This is the one statement of the order; `tests/test_backend_cleanup.py` checks
each row, `tests/pass/cleanup-exit-order.crk` checks the exit kinds,
`tests/pass/try-pending-before-defer.crk` rule 7 and
`tests/pass/temporary-exit-order.crk` rule 8 and
`tests/pass/match-ignored-owners.crk` the arms of rule 5 on the four backends.

1. Within a statement: temporaries, in reverse creation order, at the end of the
   full statement. Those of an operand that may not run (the right side of
   `and`, `or` and `catch`) end with that operand.
2. Locals dying at the same statement: reverse declaration order.
3. Scope exit (fall-through, `return`, `break`, `continue`, `try` propagation),
   per scope from inner to outer: deferred calls last in, first out, then the
   remaining owners in reverse registration order. An owner that a deferred
   call took is not among them.
4. Record: owning fields in reverse declaration order.
5. Enum: the active variant's payload, then the tag is cleared. In a consuming
   match, the owners that an arm ignores end before the body of the arm.
6. Fixed array and buffer: elements by ascending index; a buffer then releases
   its backing to its original domain.
7. Error union: the payload, only on success. A `try` that propagates destroys
   pending arguments first, then applies rule 3.
8. Return: the value is captured first, then rule 3. When `return`, `break` or
   `continue` leaves a statement, the temporaries it still holds are owners of
   the block around it: they end after the deferred calls of that block and
   before its locals. The condition of an `if` belongs to the whole `if`
   statement, so its temporaries outlive the branch and the branch's deferred calls.
9. `Arena`, `ByteBuilder` and `NativeAllocator` are one release action. `ref`,
   slices, scalars, `str` and `Allocator` own nothing and emit nothing.
10. Traps: nothing runs.

### Values that must be consumed

`base/cleanup.crk` declares the marker `trait MustConsume {}`, written
`cleanup.MustConsume` after `import "base:cleanup"`. Cleanup that can fail is an ordinary consuming
function, `fn close(file: File) -> fs.Error!void`, called as `try close(move f)`; it
ends the value by destructuring it. For a type with `impl cleanup.MustConsume for T {}`,
or a record or enum that contains one, an implicit destruction on a normal exit
is E331: reaching the end of its scope or function, `return`, `break`,
`continue`, an ignored result, an assignment over it, or a move on only one
path to a join. A `mut` local that was moved may get another such value, which must be
consumed in turn; inside a loop that is before the next iteration and before a `break`. The value must be moved: into its consuming function, to the
caller or into a container. On a `try` propagation path, and on `fail ...`,
it is destroyed by its ordinary plan and no second error is
produced. The check is static and emits no code. A marker on a type that is
neither an owner nor a host token is E334, because such a value is copied and
the move analysis does not track it.

A marked host token (`core.host.FileAccess`, `core.host.DirectoryAccess`), and any value that
holds one, has no destruction plan that would release its handle, so the rule
covers the error path too: a `try` that may propagate, or a `fail ...`,
while one is live and unconsumed is E331. So is a `try` in a later operand of a
call or constructor that already took one. The obligation moves with the value:
into a record or enum payload, a callee, a task or the caller. A consuming
`match` ends the enum and passes the obligation to the payload each arm binds;
leaving such a payload unbound (`_`, or a wildcard arm that covers it) is E331.
An enum with a token payload is move-only, like a record with a token field.

A deferred call may consume such a value: `defer fs.discard(move file)`, or
`defer close_side(move side)` for a record of a token and a `Buffer`. This
discharges the obligation for every exit of the block, the error path included.
The rules are those of any owner that a deferred call takes ("Evaluation and cleanup").

### Infallible destruction

`base/cleanup.crk` also declares `trait Cleanup { fn cleanup(self: mut Self) }`. Both
cleanup traits are recognised by their declaring module, `base.cleanup`; a user
trait spelled `Cleanup` is an ordinary trait. An impl outside the module that
declares the type is E330, as is an impl for anything but a named record or
enum, and a `cleanup` body that uses `try`: destruction cannot fail, so a body
catches its own failures. Calling `Cleanup.cleanup` from source is E333. A value
whose type has a `Cleanup` impl, or that contains one, moved on only some paths
to a join is E332, as is moving one from outside a loop before a `break` (move it
before a `return`, or after the loop), giving one that was moved before a loop a value
that it still holds at the next iteration or at a `break`, destructuring a value whose own type has a
`Cleanup` impl, or binding its payload in a consuming match (it is destroyed whole, so
use `match borrow`). So at every scope exit each such local is
statically either live or moved, and no backend keeps a drop flag. A type with
a `Cleanup` impl owns, even with no owning field, so `buffer.fill`,
`buffer.append`, `buffer.extend` and `clone` reject it as an element (E122).

The impl runs exactly once per value, on every backend, wherever the
destruction order above destroys it: at its last use, at the exit that leaves
its scope (after that scope's defers), at the end of the statement for a
temporary, or in the callee it was moved to. It runs on the whole value before
the value's owning fields are released. A value moved away is not dropped where
it was. A `let` of a `Cleanup` value whose binding is never used after its
initialiser is warning W330, since last-use timing destroys it at once; a
`defer` that uses it keeps it to the end of the block. Assigning to a field or a local
that holds a `Cleanup` value drops the old value once, before the store.

### Additions bounded by call count

Integer addition is checked: a result outside its type traps. One shape of
addition is proven unable to overflow and is emitted without the check. It
applies to a function whose declared return type is plain `i64`, `u64` or
`usize` when every `return` in it has exactly this shape:

- an integer literal `0` or `1`;
- a direct call of the same function (the callee resolves to this very
  declaration, not merely to its name); or
- a `+` of two such operands,

and the literals of each `return` total at most `1`. Every operand has the
return type itself. By induction each result is then at most the number of
calls of the function that have returned, so a sum can only overflow after
2^63 calls have run to completion. No other bound (slice length, stack depth,
input size) is assumed.

Any other return anywhere in the function disqualifies all of its additions:
a parameter, local, field or constant, a literal above `1`, literals totalling
more than `1`, a negative literal, a call of a different function, any other
operator, a cast, a bare `return`, a nested declaration, or a narrower or
non-integer return type. Additions outside `return` statements stay checked.

The interpreter, native C, Clang Wasm and Direct Wasm share one analysis and
select exactly the same additions. A selected addition is a 64-bit wrapping
add on every backend, so even the unreachable overflow is defined and
identical. No observable result, trap or output changes.

### Bounded-loop accumulators

A `+`, `-` or `*` of an accumulator update in a bounded `while` loop is
emitted without its overflow check when interval arithmetic shows it stays
inside its type for every step the loop can take (`crank_lang/ir/loop_accumulators.py`).
The check could never fail, so no result, trap or output changes; the
interpreter keeps it. All three compiled backends ask the same analysis.

- Step bound: the body's first statements are exit guards `if c { ...;
  return }` or `if c { ...; break }` with call-free conditions, and one of
  them is `if m == K`, `m >= K` or `m > K` (`K + 1`) for a literal `K`,
  where `m` is a counter local `i` or `i - b`; that comparison may also
  be one disjunct of the guard's `or`. Before the counter guard, the body
  may also bind an immutable integer from a local or from `v[i]` where
  `v` is a slice or fixed array local and `i` is a local. The read still
  runs with its ordinary index rules. It cannot change an earlier binding.
  A comparison on the copy constrains only that copy. The body's only write of
  `i` is a top-level `i += 1` after the guard, the loop condition does not
  write `i` or `b`, and the body holds no `continue`. The entry value of
  `m` is `i`'s literal initializer, or `0` when `b` is an immutable
  `let b = i` with no write of `i` between it and the loop. Scanning back
  from the loop may cross only enclosing `if` statements whose conditions do
  not write the local, never an enclosing loop. The statements between the
  guard and the increment then run at most `K - e0` times per entry.
- Accumulator: a call-free statement `x = f(x)` directly after the guard
  (or after another such statement), where `x` is an integer local the
  loop writes nowhere else. Its entry range comes from the initializer or
  `=` that the same backward scan finds, computed by the rules below.
- Operand ranges: literals; a completed cast lies in its target type; a
  local or `v[i]` of two locals has its type's range, narrowed by
  conjuncts of the loop condition that compare it with a literal (`<`,
  `<=`, `>`, `>=`, `==`), or by a call of a predicate whose body is a
  single `return` of such comparisons on its by-value parameters. A
  condition with any other call proves nothing. Everything before the
  update is call-free, so these facts still hold there. The other
  disjuncts of the counter's guard are false past it, so each that compares
  a local or `v[i]` with a literal narrows it the opposite way (`x < 48`
  gives `x >= 48`); an accumulator that writes such a local ends the proof.
- Proof: starting from the entry value, each step's range is `f` applied
  to the previous one; every operation of `f` must stay inside its type at
  every step up to the bound, or no operation of `f` is selected.

The json benchmark's digit loop is the motivating case: at most 18 steps of
`n * 10 + (data[pos] - 48)` from `0`, with `digit(data[pos])` giving
`48..57`, end at `10^18 - 1`; a 19th step could reach `10^19 - 1` and
keeps its checks. group-by's digit loop has one guard, `if data[pos] < 48
or data[pos] > 57 or digits == 10`: ten steps of the same update from `0`
end at `10^10 - 1`.

### Monotone offsets

A `-` of an unsigned difference `i - b` is emitted without its underflow
check when `i` cannot be below `b` (`crank_lang/ir/monotone_offsets.py`):

- `i` is a `mut` local whose every use other than a read is the target of
  `i += e`. Each such addition is checked, so `i` never decreases; a plain
  `=`, `-=`, `mut` lending or a borrow of `i` anywhere in the function
  voids the proof.
- `b` is an immutable local bound either as a copy of `i` (`let b = i`) or
  as `i`'s initializer (`mut i = b`). Every read of `b` follows its
  binding, so `i` is at least `b` there.

The check could never fail, so no result, trap or output changes; the
interpreter keeps it. All three compiled backends ask the same analysis. The
scanner shape `let start = pos` ... `pos - start` of the json, sort and
group-by benchmarks is the motivating case.

### Proven check elision

A backend may drop a bounds or overflow check only when the check provably
cannot fail; the program then behaves exactly as with the check. Every proof
below states the fact it records and the rule that withdraws it. A fact is
withdrawn when any statement or later operand *may write* the index or local
it names (`may_write`: assignment, `mut` lending, address capture), so a
fact never survives a write it cannot see.

Index proofs (Direct Wasm, `crank_lang/backends/direct_wasm/direct_wasm_memory.py`) record `(view, i, k)`,
meaning `i + k < view.len` (`k = -1` for `i <= view.len`), for a usize
local `i` and a cached stable view whose length cannot change in the
function; `(("limit", L), i, 0)`, meaning `i < L`; or
`(("lower", L), i, 0)`, meaning `i >= L`. A mutable slice parameter used
only for element access and `.len` is a stable view: its elements may
change, its descriptor cannot. In the native build it may also be an
argument of calls of the program's functions, which get a descriptor of their own.
A copy `let j = i`, `mut j = i` or `j = i` of a usize name restates the upper
bounds, limits and floors of `i` for `j`; from then on they rest on `j` alone.
For checked addition or subtraction of a positive literal, a distinct
usize destination inherits the source's bounds shifted by that amount.
An upper bound that leaves room for one more element before addition
can therefore prove that the resulting index is valid. The arithmetic
still traps on overflow or underflow.
When checked subtraction of a positive literal K from a stable view's
length succeeds and assigns the result to a usize local, the local and
the next K − 1 positions lie within the view. A shorter view still traps
at the subtraction. Assigning the length itself proves only an endpoint.
A usize set to a literal L >= 1 has the floor `i >= L`, which survives every
checked `i += x`; `s.len != 0`, or a false `s.len == 0`, gives a length of at least 1.
Past `if c { i += k }` with no else, a fact `i + b < s.len` from before it and a
guard `i + g < s.len` in `c` leave `i + min(b, max(b, g) - k) < s.len`.
A true `i + k < j` between usize names, where `j + m < s.len` holds, gives
`i + (k + m + 1) < s.len` (`<=` gives one less); the new fact rests on `i` alone.
`let j = i` also gives `j <= i`, which lasts while `j` is only lowered and `i` only
raised by checked steps; with `i <= s.len` it proves `s[j..i]`, so the C emitter drops
that range check. Past a while loop without break or continue, a fact on its index that held
at entry and at the end of its body holds (`loop_invariant_facts`), in C as in Direct Wasm.
The native build also keeps upper bounds over a slice or buffer whose length
may change, held in a name or in a field of a record name: such a fact ends
at the first statement that uses the name as anything but the base of an
element access or of `.len` (for a field, any read of a field of the record
as an index base, an index or an operand), and a name that is lent or has
its address taken in the function holds none, but a read-only record parameter.

- Dominating length tests (`bound_facts`): a condition `i < s.len`,
  `i + k < s.len`, `i + k <= s.len` (with `k >= 1`), or `k < s.len - i`
  (directly or through a `let` bound to `s.len - i`) proves the fact inside
  the guarded region: the right operand of `and`, a `while` body, and the
  code after `if c { ...; return }` with the comparison negated. The
  negated comparisons of `a` hold in the right operand of `a or b`, minus
  facts whose index `b` may write. Operands are
  checked usize values, so a comparison that evaluated compares exact
  values. `s[i + k']` is then unchecked for `0 <= k' <= k`, and the
  addition cannot overflow because it stays below a length. A fact is
  dropped when another operand of the same condition may write the index.
- Native and Direct Wasm can use the same guard facts for reversed or
  negated comparisons and for nested checked `usize` additions of literal
  offsets. For example, `!(i >= s.len)` implies `i < s.len`, while
  `i != s.len` alone does not. Normalization leaves the evaluated expressions
  intact. A separate validator checks that the original branch forces the
  comparison, the comparison has the same truth value for every ordering,
  and the offset matches the same binding and literal sum. Validation
  examines at most 64 guard nodes and eight literal additions per offset.
  If validation fails, that proposal supplies no fact. The ordinary rules
  for writes and stable views still apply.
- Length facts: `a.len <= b.len`, `<` or `==` between two stable views (also `!=`
  negated) records `(("covers", b), a, 0)`, so an index proven below `a.len` is
  below `b.len`, also through a chain of views. `a.len >= L` with a literal `L`
  records `(("atleast", L), a, 0)`: a literal index below `L`, or `i + k` with
  `i < L - k`, needs no check. The length of a stable view never changes, so these
  facts end only with the region that learned them.
  An immutable usize binding initialized by `let n = a.len` or copied from
  such a binding can stand for `a.len` in a guard. The binding is tracked by
  identity from its declaration and must be neither a borrow alias nor
  address-taken. The slice descriptor must itself be stable. Hence the
  copied value still equals that exact slice's length when the guard runs.
  For example, reaching the loop after `if b.len < n { return false }`
  establishes `a.len <= b.len`. In a loop dominated by `i < a.len`, it
  follows that `i < b.len`. A changed scalar or descriptor cannot supply
  this equality, and a snapshot of a different slice proves a relation
  only for that slice. The entry guard and loop condition still execute.
- Slice proof validation: for a proposed unchecked element access, the
  shared validator matches the original index operand and signed literal
  offset, proves a strict upper bound from live facts and checks a floor
  before subtraction. If the bound uses a shorter view, the validator
  follows length inequalities from that view back to the accessed view.
  The same requirement applies to minimum lengths used for masked indexes.
  For native range checks, both `start <= end` and `end <= view.len`
  must hold. An unvalidated proposal leaves the check in place. These
  checks assume the emitter's live facts and binding identities are sound.
- Assertions: past `assert(c)` the condition held, since a false one trapped
  (R010). `assert(left.len == out.len)` before `for i in 0..out.len` thus removes
  the check of `left[i]`; the assertion itself stays.
- Range loops: `for i in a..b` tests `i < b` and writes `i` only in its step, so
  the facts of that test hold in the whole body, also after a `continue`. A
  literal `a >= 1` adds `i >= a`, so `s[i - 1]` needs no check under `1..s.len`.
- Literal loop bounds for fixed arrays (`proven_array_index`): `i + k < L`
  with a literal `L` proves `i < L - k`; an index `i + k'` into a fixed
  array of `n >= limit + k'` elements needs no check. A literal index below
  the array size needs none either. An index whose address was taken never
  qualifies. Element addresses computed under such a fact are cached until a
  statement may write the index. Before omitting the fixed-array check on
  this basis, both emitters independently match the original binding or
  record field and verify that the largest possible index is at most
  `n - 1`. The addition is evaluated in mathematical integers for this proof.
- Passed-check reuse (`sure_indexes`): a checked `s[i]` that the statement
  evaluates on every path (operands that always run, only the left side of
  `and`/`or`) leaves `(s, i, 0)` behind once the statement completes,
  provided the statement cannot write `i`.
- Refuted disjunctions (`refuted_indexes`): a false `a or b or c` evaluated
  every disjunct, so an index check each disjunct always runs has passed. This
  holds in the right operand of `or` and after `if a or b { ...; return }`.
- Condition-undo rule: a fact learned from a condition holds only inside the
  region the condition guards. The proven set is saved before the region and
  restored after it (`and`/`or` operands, nested statement bodies, loop
  bodies), except for facts every path through the statement established
  and the negated condition of an early-returning `if`. A `while` condition's
  facts enter the body only after the condition held in that iteration.
- Exact steps: `i += k` with a fact `i + k' < len`, `0 <= k <= k' + 1`,
  cannot overflow, because the result is at most a length; for a length
  fact `k <= k' + 2` also holds, since every length stays below `2**63`.
  For a proposed unchecked `usize` step based on these facts or a literal
  limit, a separate validator reconstructs an upper bound from the live
  facts at the assignment. It must be at most `2**64 - 1 - k`. If either
  this validation or the fixed-array validation fails, the corresponding
  proof cannot remove the check. Both validators rely on the emitter to
  track fact lifetimes and invalidate facts on writes.
  `i += k` turns `(s, i, j)` into `(s, i, j - k)` while `j - k >= -1`.
- While-loop invariants (native C and Direct Wasm): a `while` without break or continue
  whose condition cannot write `i` tests its condition only on entry and
  at the end of its body, so `(s, i, min(a, b))` holds after the loop when
  `(s, i, a)` holds on entry and `(s, i, b)` at the end of the body.
  `while i < s.len { ...; i += 1 }` thus leaves `i <= s.len`.
  Before accepting this bound, both emitters independently check the
  proposed inequality against the entry and body-end facts. A lend of
  the index or its containing record in the condition, a jump to this
  loop or a deferred call blocks this proof. A separate fact inferred
  from a false loop test also requires that no break can exit this loop.
- Floors and descending indexes: `L < i`, `L <= i` (L ≥ 1) or `j + L < i`
  with `j` a usize records `i >= L + 1` (`i >= L`) in the guarded region.
  `mut i = s.len` or `i = s.len` records `(s, i, -1)`. `s[i - c]` with
  `c >= 1` is then unchecked, with no subtraction check either, under
  `i >= L` with `L >= c` and `(s, i, k)` with `k >= -c`. `i += k` keeps a
  floor; `i -= k` lowers it by `k`.
- Lowering writes: an upper fact (a length or limit fact, not a floor)
  survives a statement whose only writes of `i` are checked usize
  `i -= x`, since each either lowers `i` or traps. A loop that only counts
  down therefore keeps `i <= s.len` from before the loop.
- Remaining-length sums: `j + k < s.len - i` (or `<=`, directly or through a
  `let` bound to `s.len - i`) records `(s, j, k, i)`, meaning
  `j + i + k < s.len`, withdrawn when either `j` or `i` may be written; it
  also proves what `(s, j, k)` proves. `x = i + j` or `let x = j + i` under
  it records `(s, x, k)`, so `if count > s.len - at { return }` followed
  by `mut end = at + count` gives `end <= s.len`.

Slab brand proofs (all compiled backends; `crank_lang/semantics/origins.py` `Brands`, marked
`proof="slab-brand"` on the IR index node, checked by `crank_lang/ir/ir_verify.py`) record
that the id indexing `s[id]` was minted by the slab place `s`.

- Claim: at every accepted `s[id]`, `id_index(id) < s.len`.
  1. Only `slab_push` creates an id (no literal, cast or arithmetic), and at
     creation its index is `s.len - 1`.
  2. `s.len` never decreases while an id branded `s` can be used: only
     `slab_clear`, moving, reassigning and destroying the slab lower it, and
     each ends the brand (invalidation below). A slab never reallocates.
  3. An id reaches a use through locals, parameters and results, whose
     brands are tracked, or out of an element of `s`, where the closure rule
     admitted only ids branded `s`.
  4. So the id was minted by this `s`, and by 1 and 2 it is below the length.
- Brands: a brand is a slab named by a parameter or an owning local and its
  fields; a slab reached any other way (alias, view, container element) has
  no brand and its ids are rejected. A local's brand is the union over every
  value it is ever given, so a branch merge of two slabs is rejected (E240).
  An id parameter is bound to the one slab parameter it is used with, a
  result to the slab parameters it comes from, and each call checks the
  actual arguments against that summary; summaries reach a fixed point over
  recursion. An id whose source the analysis does not model is rejected.
- Closure: `slab_push(mut s, v)` and assignment through `s[id]` accept only
  values whose ids are all branded `s` (E241). Ids are not stored through
  `mut` parameters, aliases, contexts or `Buffer` elements, and do not cross
  foreign calls or exports (E243, E325).
- Invalidation: `slab_clear(mut s)`, `move s`, assignment to `s`, the end
  of the scope that owns `s`, and a call whose callee does any of these to
  the slab parameter bound to `s` withdraw the fact. Every binding whose
  brand includes `s` is then dead: any later read is rejected (E242), as is
  a value computed in the same statement before the clear, and a returned id
  branded by a local slab. A loop body is analysed twice so a clear reaches
  the uses of the next iteration; a clear inside `defer` is rejected. Ids
  from before a clear are therefore rejected at compile time, never trapped.
- Elision: native C and Clang Wasm emit `data[id]` without `uni_index`;
  Direct Wasm emits `base + id * stride` without the compare. The
  interpreter keeps the R004 check. It cannot fire in an accepted program,
  by the claim, so all four backends return the same results and traps.

Range proofs (Direct Wasm, `crank_lang/backends/direct_wasm/direct_wasm.py`) compute an inclusive
`(low, high)` per integer expression from types alone.

- Operand type ranges (`value_range`, `exact`): a value lies inside its type,
  a completed checked cast or operation inside its result type, and a literal
  is its own range. `a & b` lies between 0 and the highest value of a side that
  is never negative, such as a literal mask. `+`, `-` and `*` whose mathematical range fits the result
  type run without overflow checks; a cast whose source range fits the target
  runs without a check.
- Immutable locals keep the range of their initializer. A mutable local
  never has a recorded range, so no write can invalidate one.
- Guard-narrowed casts (`learn_range`): after `if x < A or x > B { ...;
  return }` the rest of the block sees `A <= x <= B`, for an immutable local or
  an immutable scalar parameter; control only continues when every
  comparison was false, and nothing can write the local.
- Bounded steps (native, `bounded_accumulators` in `crank_lang/backends/c/backend.py`): in a slice
  loop, an unsigned sum whose only uses are `sum += narrow as T` grows by at
  most the narrow maximum per statement and the trip count is fixed at entry.
  One entry test `len <= (max - sum) / step` selects an unchecked copy of the
  loop; when it fails the fully checked loop runs. Any other use of the sum,
  or a nested loop around the statement, disqualifies it.
  A signed sum of narrower elements (`total += x as i64` with `x: i32`) moves by
  at most the largest magnitude `m` of the narrow type per statement. With
  `-2^(w-2) <= sum < 2^(w-2)` and `len <= 2^(w-2) / m`, `w` the width of the sum,
  every partial sum stays inside the type.
- Sums of one width (native, `magnitude_sum`): a loop that only does `sum += x`
  with `i32` or `u32` elements first adds, in 64 bits, the elements and their
  magnitudes. When `|sum|` plus all magnitudes fits the type, no partial sum can
  overflow and the total is stored. Otherwise the checked loop runs from the
  first element and traps where it always did, or does not trap. The first pass
  needs 16 to `2^31` elements, so its own totals cannot overflow; it has no other
  effect. Clang Wasm keeps the checked loop, as it has no vector instructions.

## Errors, capabilities, and allocation

`E!T` is either a T or a value of the error enum `E` ("Typed errors"). The enum
is always written: `!T` and `fail` with a string are E316. A program
declares its own in one line:

```crk test
error Bad { Digit = "not a digit" }

fn digit(byte: u8) -> Bad!u8 {
    if byte < '0' or byte > '9' { fail Bad.Digit }
    return byte - '0'
}
```

The statement `fail Bad.Digit` leaves the enclosing function with that error,
after the same cleanup as a `return`. The value
starts on the line of `fail` (E002), and `return fail(x)` is E002: the
statement has one spelling. `fail` is a reserved word. `try` propagates; `catch`
handles with a lazily evaluated fallback. Ignoring an error-valued expression is
rejected (E151). An error value may be stored under a name, and then something must read that name:
`let ok = check(tag)` with no later `ok` is E151 as well, also when a `mut` name is only set again.
`let _ = check(tag)` ignores the error on purpose.
A function or closure that returns `E!void` succeeds when its body ends,
as if a bare `return` stood before the closing brace; failure is always written.
One that returns a value must return it on every path (E105).
Implicit success conversion wraps values at typed value boundaries, including
arguments, constructors and nested error unions. Returning `E!T` as `E!E!T` produces
an outer success containing the original result; explicit `try` instead propagates
failure. View elements and mutable arguments require compatible storage layouts:
borrowing cannot insert an error tag or change element stride.

`using C` gives access to the matching scoped context as `context`; compiled calls
pass a hidden pointer. `with C = value` creates a scoped value. Each function has
one declared context; different contexts may be nested. User contexts cannot own
buffers yet. Mutable fields require `mut`. `IO` is the context of the standard streams. It
is bound from the `Host` that `main` takes, with `with IO = stdio(host)`, or from two of its
streams, with `with IO = host.context_of(move input, move output)`; the literal `IO {}` is E141
outside `core.host` ("Host capability tokens").

`core.io.read_all(mut allocator) -> io.Error!Buffer(u8)` reads the input of the bound `IO` to
its end and `core.io.write_all([]u8) -> io.Error!void` writes to its output; both declare `using IO`.
`core.io.read_stream(ref Stream, space: mut Allocator) -> io.Error!Buffer(u8)` and
`core.io.write_stream(ref Stream, []u8) -> io.Error!void` need no context: the Stream
token is the authority. `core.io.read(ref Stream, into: mut []u8) -> io.Error!usize`
streams: one host read of at most `into.len` bytes (at most 2^30 per call),
returning the count, 0 at end of input, with the same right and handle checks
and `InputFailed` (`tests/fixtures/host-stream-read.crk`). It uses the
`read` import on Wasm and `fd_read` under `--wasi`. Each checks its right first (`NoInputRight`,
`NoOutputRight`) and then the handle: stdin reads, stdout and stderr
write. A write to stderr uses the `write_error` import on Wasm and `fd_write` on
descriptor 2 under `--wasi`. Results that allocate take the allocator explicitly: `read_stream` and
`read_file` place the returned buffer in `space` (an Arena, a SystemAllocator
or a forwarded Allocator); there is no implicit allocator. The `write_stderr` intrinsic behind the stderr handle and
`core.host.stream_handle` are reserved to `core.*` modules (E204).

`core.io.read_exact(ref Stream, into: mut []u8, received: mut usize) -> io.ExactReadError!void`
fills exactly the given slice without allocating or reading ahead. Each call
sets `received` to zero before checking the input right and handle, then adds
the count from each successful read. An empty slice requires the same authority
but makes no host read. Early EOF gives `StreamEnded`, a host failure gives
`InputFailed`, and a denied stream gives `NoInputRight`. On failure the
stream remains advanced by `received` bytes, available in `into[0..received]`.
Success means `received == into.len`.

`Host.files` is a `DirectoryAccess`: the working directory of the process, with the rights to
read (1) and write (2), which only shrink (`core.dir.read_only`). It opens
nothing and needs no `close`; `core.host.take_files(move host)` takes it out of the
`Host` as a token of its own, which must then be consumed. `core:dir` works with it
("Directories"). No path given to it, and no link, leads out of that directory.

`Host.process` is a `ProcessAccess`: the right to start another program of the host
and wait for it, through `core:process` (docs/reference/process.md). It needs the
permission `process` ("Permissions"); `core.host.take_process(move host)` takes it
out of the `Host`. Hosted native builds and the interpreter support POSIX and
Windows. On Windows, `core:process` accepts UTF-8 words and starts a
`.exe` using Microsoft CRT argument quoting. A Wasm build of a program
that imports `core:process`, on either Wasm backend, is **E209** at that import.

[Environment grants](docs/reference/environment.md) hold only explicitly added
entries. `environment.copy_from` requires `env` and a host. Reading an existing
grant needs neither. `process.run_env_timeout` requires `process` and launches
an explicit path with just the supplied entries, even if the grant is empty.
Its timeout and capture rules follow `process.run_timeout`.

`process.run_inherit(access, program)` gives the child the standard output and error of
the program itself instead of capturing them, and returns the exit status.

[Process waits](docs/reference/process.md) can use
`process.run_timeout(access, program, mut output, mut errors, limit, timeout_ms)`.
A negative `i32` budget fails before launch. The wait budget starts after
launch. Zero requests an immediate completion check. At expiry the host
terminates and reaps the direct child and discards both captures.
`WaitError.ProcessTimedOut` leaves the output builders unchanged. Termination and
reaping may extend past the budget. The host never relaunches automatically.
The time budget does not bound descendants or temporary storage.

On Linux, `process.run_group_timeout` takes the same arguments and uses the
same wait budget as `run_timeout`. It starts the child in a new session.
On expiry or a capture failure while the child is running, the host sends
`SIGKILL` to the initial process group before reaping the direct child.
Only the direct child is waited for. Helpers that leave the group or change
credentials may survive. A normal direct-child exit ends the wait without a
group signal. Embedders must leave the default `SIGCHLD` disposition in place
and reserve reaping this child to the runtime. Native execution requires
`POSIX_SPAWN_SETSID`. Unsupported hosts return `ProcessFailed` before launch.

For `process.run_limited` and the timed operations, `limit` bounds the
bytes appended from each stream separately. On Linux, with a limit below
the maximum `usize`, the interpreter and hosted native runtime drain both
streams through nonseekable pipes. Each temporary file holds at most
`limit + 1` bytes to detect truncation. After the direct child exits, the
host samples the bytes pending on each pipe and finishes capture without
waiting for descendants to close their ends. Later writes may fail with a
broken pipe. Other hosts, `process.run` and the maximum limit use seekable
temporary files with no bound on the size of the full output.

[`process.Children`](docs/reference/process.md#several-programs-at-once) owns
several running programs. `process.children(mut space)` makes one,
`process.start(access, mut running, command, tag, limit)` launches a program and
returns, and `process.wait_any(mut running, mut output, mut errors)` sleeps until
one has ended. It appends the captured output and returns `None`, or an `Ended`
with the tag, status and truncation flags. Of several that have ended, the one
started first comes first. `process.count(running)` counts those not yet returned.
Standard input of these children is empty. Destroying a `Children` kills and
reaps the direct children that still run; a trap does not. Only `start` needs
`ref ProcessAccess`. Tests: `tests/test_process_children.py`.

On Linux, [two-stage pipelines](docs/reference/process-pipelines.md) use
`process.pipeline_timeout(access, first, second, input, mut output, mut errors, limit, timeout_ms)`.
The first stage receives the input slice and pipes stdout to the second.
Early input closure discards unsent bytes. The host limits second-stage
stdout and combined stderr separately and returns both exit statuses and
truncation flags. The maximum `usize` limit is invalid. One wait budget
begins after both launches. Failure to launch the second stage or expiry
stops and reaps remaining direct children without appending either capture.
Other hosted systems return `ProcessFailed` before launch.

`core:net` supports explicitly granted connections on the interpreter,
hosted native builds and both hosted Wasm backends with the
[`env` network imports](HOST-ABI.md#network-channel). Reachable operations
require the `network` permission when a permissions table is present.
Neither that permission, standard streams nor numeric addresses supply
a grant. Importing `core:net` in freestanding Wasm, a component or
a WASI Preview 1 command without a socket adapter is **E209**.
Hosted WASI commands select one [socket adapter](HOST-ABI.md#wasi-socket).
`--wasi-socket` enables one `net.take` claim on a preconnected stream
at descriptor 3. `--wasi-requests` enables one `net.dial` or
`net.accept_once` request through a dedicated host channel at descriptor 4.
`--wasi-batch` enables ordered requests through descriptor 5.
`--wasi-grants` enables `net.take_grants` with independent nonblocking
streams at descriptors 6 through 13. The first three adapters use blocking
descriptors at claim time. The host must match requests to the exact
grants before making contact and validate preconnected sockets before
launch. A wrong claim kind, missing socket, wrong blocking mode or
insufficient read/write rights gives `ConnectionNotGranted`. Combining any socket
adapter with WASI filesystem operations is **E214**. Reachable network calls in freestanding
native builds are **P001**.

[`core:listener`](docs/reference/listener.md) is for a service that stays up. The launcher
binds and listens (`crank-stream --listen LOCAL --accept-from RANGE --max-connections N`);
the program takes the open listener with `listener.open(move host)` and can only accept:
no call of the library or the runtime opens a socket, binds, listens or connects. There
is no default range of peers, a peer outside every range is closed before the program
sees it, and at most N connections, 1 to 8, are open at once.

- `accept` and `accept_wait` give a `net.GrantedConnection`, which the calls of `core:net`
  serve and which must be consumed. `keep` moves it into the table of the listener and
  gives a copyable `Peer`; `read`, `write`, `close_peer`, `watch`, `wait` and `release`
  take the listener and the name. A name that is closed, released, reused or made by
  `nobody()` is `PeerGone`.
- A `Listener` must be consumed by `listener.close`, which also closes what it keeps.
- The permission is `listen`, beside `network`.
- Native builds only. The interpreter and both Wasm backends give `Unavailable` from
  `open`, and so does a native build with connections fixed at the build or with task
  I/O under `--parallel-io`. A native program that the launcher did not start gets
  `ConnectionNotGranted`. WASI without a socket adapter, components and freestanding builds are
  E209 at the import, as for `core:net`.
- A program without `core:listener` has the same generated code as without the module.

[`core:server`](docs/reference/server.md) manages one loop in a native build.
The maximum `--max-connections` table size is 1,000,000 on Linux (`epoll`),
10,000 on experimental macOS (`kqueue`) and 512 on experimental Windows (`WSAPoll`).
On Windows the launcher requires `--experimental-windows-server` with `--listen` for this module.
The host must supply sockets and memory for the requested load. A range beyond loopback
requires `--max-per-address` for one address or IPv6 /64. No call opens a socket, binds, listens or connects.

- `server.open(move host, mut allocator)` takes the listener and allocates its whole table from that
  allocator. The server makes no later allocations from it. Without a grant, `open` gives `NoGrant`
  on Linux and macOS or `NoBackend` on Windows. Insufficient allocator space gives `OutOfMemory`.
  A `Server` must be consumed by `server.close`, which also closes every connection.
- `accept` gives a copyable `Peer`, which cannot be made outside the module (E206). `read`, `write`,
  `finish` and `address` take the server and the name. After `drop` the name is `PeerGone` for good, also
  while its place has another client. `drop`, `watch` and `deadline` ignore such a name.
- [`accept_with`](docs/reference/server.md#accepted-socket-options) takes an `AcceptPolicy`
  for one accepted peer. Its `no_delay` and `keep_alive` fields select `Setting.Default`
  (leave the socket unchanged), `On` or `Off` for `TCP_NODELAY` and `SO_KEEPALIVE` respectively.
  Ordinary `accept` leaves both unchanged. If applying the policy fails, the server drops
  that peer before returning the error.
- `set_no_delay` and `set_keep_alive` change a live peer. `no_delay` and `keep_alive` read the
  effective booleans from that socket. A stale name gives `PeerGone`, an unsupported option
  gives `UnsupportedOption` and other option failures give `OptionFailed`.
- `wait` reports watched peers that are ready and peers whose deadline has passed, each at most once, whether
  a client is at the door, and whether the service has to stop. Between `open` and `close`,
  SIGTERM and SIGINT on Linux and macOS request a stop. Windows uses a launcher stop event.
  Where a Windows console handler is installed, Ctrl+C and Ctrl+Break also request a stop.
  On stop, `accept` gives `Stopping` and existing peers can drain.
- Opening requires `listen` and `clock`. Acceptance and option setters use `listen`.
  `read`, `write`, `address`, `no_delay` and `keep_alive` need `network`.
- The interpreter, both hosted Wasm backends, other native systems, and native builds with connections
  fixed at the build or with task I/O under `--parallel-io` give `NoBackend` from `open`. WASI, components
  and freestanding Wasm are E209 at the import.
- A program without `core:server` has the same generated code as without the module.

Hosted launchers grant each of the following operations separately.

- [DNS](docs/reference/dns.md) consumes a Host for one lookup of an
  authorized name and address family. Returned addresses carry no authority.
- [UDP](docs/reference/udp.md) binds a guest socket to one numeric peer.
  Each send or receive operates on a single datagram, including empty ones.
- [TCP reconnects](docs/reference/tcp-client.md) consume ordered grants.
  The launcher can retry a refused dial within the same grant and deadline.
- [HTTP exchanges](docs/reference/http-exchange.md) use a borrowed connection
  and caller buffers. HTTP headers cannot grant access to another peer.
  A POSIX host can wrap an outbound connection in [TLS](tools/connected_stream/tls.md)
  with a supplied CA bundle and verified server name.

The following operations use TCP streams.

- `net.take(move system)` claims a preconnected stream from the
  [launcher](tools/connected_stream/README.md). A POSIX inherited listener
  or Windows shared listener can serve an ordered list of grants. Every
  accepted source address and port must match the next grant. Each
  connection gets a fresh guest. No guest receives the listener.
  By default the launcher serves up to eight peers sequentially, stopping
  on failure. With `--parallel-peers`, all 2 to 8 peers must be admitted
  before any guest starts. `--peer-workers N` admits up to 32 peers and
  runs at most N guests at a time, with N from one to eight.
- On POSIX and Windows the launcher can authorize one
  [guest endpoint request](tools/connected_stream/guest-endpoints.md).
  `net.dial(move system, peer)` requests a connection to the exact numeric
  peer granted by `--network --guest-dial --peer PEER`.
  `net.accept_once(move system, local, peer)` requests a single bind, listen
  and accept under `--network --guest-listen LOCAL --peer PEER`. The peer
  includes the source port. The listener closes after the first accept,
  including on denial. No listener or reusable authority reaches the guest.
- All three calls consume the Host and return `net.Error!net.Connection`.
  The launcher checks direction, family, address bytes and nonzero ports
  against the grant before opening an endpoint. It refuses wildcard,
  scoped and mapped endpoints. No name lookup, fallback or retry occurs.
  Missing, mismatched and OS-denied grants give `ConnectionNotGranted`, setup timeout
  gives `TimedOut` and other socket setup failures give `ConnectionOpenFailed`.
  Transport errors can also surface during negotiation.
- `net.read(mut conn, mut into) -> net.Error!usize` and
  `net.write(mut conn, data) -> net.Error!usize` transfer bytes through
  the dedicated host channel. The slice types are `mut []u8` and `[]u8`.
  Each call transfers at most 65536 bytes, can return a short count and
  returns zero immediately for an empty slice. A zero read into a nonempty
  slice means EOF. A successful nonempty write reports progress into
  the host channel. It gives no guarantee of delivery to the peer. The
  caller advances by the returned count. Errors are `ConnectionReadFailed` and
  `ConnectionWriteFailed`, respectively.
- [Exact transfers](docs/reference/net.md) repeat short operations until
  the slice is complete or an error occurs. Both helpers return
  `net.Error!void` and reset a mutable `usize` counter to zero on entry.
  `net.read_exact(mut conn, mut into, mut received)` reports the number of
  bytes read, including on `UnexpectedEof` or `ConnectionReadFailed`.
  `net.write_all(mut conn, data, mut sent)` reports bytes accepted by the
  host channel, including on `ConnectionWriteFailed`. An empty slice succeeds
  without performing I/O.
- `net.read_exact_cancellable` and `net.write_all_cancellable` take the
  same arguments as their exact counterparts followed by a `task.Cancel`.
  They return `net.TransferError!void`, including `net.Error` and
  `task.Error`. They reset the counter on entry, check the token immediately
  before each nonempty transfer and keep the count of completed bytes on
  cancellation or deadline expiry. A live monotonic token also bounds
  each wait on the guest channel by the original absolute deadline.
  A completed transfer counts even if the deadline passes during the
  operation. There is no check after the final transfer. An adapter
  unable to bound the wait reports `ConnectionReadFailed` or `ConnectionWriteFailed`
  before attempting the transfer. See [network deadlines](docs/reference/net.md#cancellation-and-deadlines)
  for host coverage. A copied token cannot observe a later cancellation
  request in a different task.
- `net.cancel_signal()` constructs a fresh `net.CancelSignal` that can be shared
  by reference. `net.request_cancel(ref signal)` sets its atomic flag
  permanently. `net.read_exact_interruptible` and `net.write_all_interruptible`
  take the exact transfer arguments followed by `ref signal` and a host
  `time.Clock`. They return `net.TransferError!void`. For each nonempty
  transfer they check the signal and bound the host wait with a fresh 10 ms
  monotonic deadline. A wait deadline triggers another signal check and retry.
  On observation of the signal, they return `Cancelled` with the transferred
  prefix counted and the connection still open. An empty slice succeeds
  with a zero counter. The test clock or an adapter without bounded waits
  reports `ConnectionReadFailed` or `ConnectionWriteFailed` before any host transfer.
- A connection is affine, implements `MustConsume` and cannot be shared
  between tasks. `net.close(move conn) -> net.Error!void` consumes it
  even on `ConnectionCloseFailed`. `net.discard(move conn)` closes it and ignores
  the status. The host retains responsibility for the TCP socket.

- `net.split(move conn) -> net.Duplex` consumes a connection and gives
  the two directions to separate affine `MustConsume` tokens. Destructure
  the pair to use its `net.Reader` and `net.Writer`. A mutable loan of the
  reader permits `net.read_half`, `net.read_exact_half_cancellable` and
  `net.read_exact_half_interruptible`. A mutable loan of the writer permits
  `net.write_half`, `net.write_all_half_cancellable` and
  `net.write_all_half_interruptible`. The half operations follow the same
  progress, empty-slice, EOF, cancellation and deadline rules as their
  corresponding whole-connection operations. Tasks may borrow the two
  directions independently. After the loans end, calling
  `net.reunite(move reader, move writer) -> net.Connection` consumes both
  tokens and recovers the connection without performing I/O. Only the
  whole connection can be closed. The one-shot host grant prevents a
  guest from holding halves from different connections at the same time.

On POSIX, Windows and WASI Preview 1, [ordered batches](docs/reference/net.md#ordered-batches) allow
two to eight connections in the same guest. `net.batch(move system)`
consumes the Host and returns `net.Error!net.Batch`. This affine
`MustConsume` token requires a distinct launch grant. Single-connection
claims cannot consume batch slots and batch claims cannot use a single
stream. A mismatch consumes the launch grant and fails with `ConnectionNotGranted`.

`net.dial_next` and `net.accept_next` borrow the batch mutably and request
only its next exact endpoint. All slots share one direction. For accepts
the launcher owns one fixed listener and checks each peer's source address
and port. No second socket may be active before `net.disconnect` succeeds.
`net.send` and `net.receive` borrow the batch mutably and transfer at most
65,535 bytes per call. The count reports a single TCP operation. Zero on
a nonempty receive means EOF. Empty slices return zero locally. A denied
request or failed socket operation ends the batch without replay.
`net.discard_batch(move group)` consumes the token. The launcher closes
remaining sockets on release, failure or expiry of the one session budget.

`Host.anywhere` is an `AnywhereAccess`: the right to open what any path of the host
names, such as an argument `/etc/hosts` or `../other/file`. It is the only way to
a file outside the working directory, it needs the permission `anywhere`
("Permissions"), and `crank effects` shows each function that reaches it. A project
whose `[permissions]` name neither `anywhere` nor `extern` and `unsafe`, which could get
around it, is proved to stay beneath its working directory. `core.host.take_anywhere(move host)` takes it out of the `Host`. It opens:

- `fs.open_path(ref AnywhereAccess, name: []u8) -> fs.Error!FileAccess`: an existing file,
  for reading. Links are followed, and FIFOs and devices open; a directory is
  refused. `fs.read_path(ref AnywhereAccess, space: mut Allocator, name: []u8) ->
  fs.Error!Buffer(u8)` reads it whole. `fs.read_path_into(ref AnywhereAccess,
  into: mut []u8, name: []u8) -> fs.Error!usize` reads the whole file into
  caller storage and returns the number of bytes used. The remainder is
  untouched. If the slice fills, one more byte is requested to detect EOF,
  which can block on a pipe. Excess input leaves the prefix in the slice and
  fails with `ReadTooLarge`. Both helpers close the file on every exit.
  Native POSIX paths are raw bytes.
  On Windows the native, interpreter and Node hosts decode the name as UTF-8,
  preserving an initial U+FEFF. Malformed UTF-8 fails with `InvalidPath`.
- `dir.open_path(ref AnywhereAccess, name: []u8) -> fs.Error!DirectoryAccess`: a directory, with
  the rights of the token. From there on no link is followed and nothing leads out.

To write the file a user names, open its folder and write beneath it:

```
let folder = try dir.open_path(host.anywhere, path.folder(named))
defer dir.discard(move folder)
let at = try path.parse(mut space, path.last(named))
try dir.replace_file(folder, at, contents)
```

File handles. A `core.host.FileAccess` is an open file (private `handle: i32`, the
host's descriptor, and `rights: u32`). `fs.open_path`, `dir.open_read`,
`dir.create` and `dir.create_new` return one, with either the read or the write
right, and `core:fs` streams through it:

- `read(mut FileAccess, into: mut []u8) -> fs.Error!usize` makes one host read of at most
  `into.len` bytes (at most 2^30 per call) and returns the count; 0 means end
  of file. `read_all(mut FileAccess, space: mut Allocator) -> fs.Error!Buffer(u8)`
  reads the rest of the file into `space`, as below. Both fail with
  `NoReadRight` without the read right, then `ReadFailed`.
- `read_exact(mut FileAccess, into: mut []u8) -> fs.Error!void` fills the caller's
  slice without allocating. Each short read advances the position and the next
  call reads into the remaining space. Early EOF or a host read error fails with
  `ReadFailed`. Bytes already read remain in the slice and the position stays
  advanced. The read right is required even for an empty slice, which otherwise
  succeeds without a host read.
- `read_at(mut FileAccess, into: mut []u8, position: u64) -> fs.Error!usize` is `read` from that
  byte of the file on; 0 means that the file ends there or before. It does not move the
  place where `read` goes on. A pipe or a device that has no positions fails with `ReadFailed`.
- `read_exact_at(mut FileAccess, into: mut []u8, position: u64) -> fs.Error!void`
  fills the slice by continuing short positioned reads. It leaves the sequential
  read position unchanged even on failure. Early EOF, a failed read or overflow
  of the next offset yields `ReadFailed` and preserves the prefix already read.
  An empty slice checks the read right and performs no host call.
- `write(mut FileAccess, data: []u8) -> fs.Error!void` writes every byte, continuing
  short writes, or fails with `NoWriteRight` or `WriteFailed`.
- `writeback(mut FileAccess, offset: u64, length: u64) -> fs.Error!bool`
  requests writeback of the byte range `[offset, offset + length)`.
  A true result means the host accepted the hint. The host can round the
  range to pages or block during submission. Success gives no guarantee of
  completion, ordering or durability. Zero length or a mathematical end
  greater than 2^63 - 1 fails with `SyncFailed` even on an unsupported host.
- `sync_data(mut FileAccess) -> fs.Error!bool` requests a data-only sync of
  the whole file. True means the host completed the data barrier, including
  metadata needed to retrieve the bytes, such as a changed file length.
  Other metadata such as timestamps and the containing directory entry
  receive no guarantee.
- Both operations require the write right first (`NoWriteRight`), carry
  the `files` effect and preserve the cursor. False means unsupported.
  Other host failures report `SyncFailed`. Neither operation falls back to
  `sync`. Linux native and interpreter providers use `sync_file_range` with
  only `SYNC_FILE_RANGE_WRITE` for writeback and `fdatasync` for data sync
  when available.
  Other systems and both Wasm backends return false after argument and
  rights checks. Keep the final file and directory barriers for durable
  publication. See [file writeback](docs/reference/file-writeback.md).
- `sync(mut FileAccess) -> fs.Error!void` waits until the bytes are on the disk, or fails
  with `NoWriteRight` or `SyncFailed`. The name of a new file lasts only after
  `dir.sync` of its directory.
- `size(ref FileAccess) -> fs.Error!u64` is the size of the file in bytes as the host has it
  now, or fails with `SizeFailed`. It needs no right: any open file has a size.
- `kind(ref FileAccess) -> fs.Error!fs.Kind` queries the held object, even after its name
  has been moved or replaced. `fs.Kind` has two variants (`Regular`, `Other`) and implements
  `Equal`. `Regular` identifies a regular file, and `Other` identifies another known
  file type. An unavailable query or indeterminate type fails with `Unavailable`, a denied
  query with `PermissionDenied`, and any other failure with `ReadFailed`. The call needs
  neither read nor write right, allocates no guest storage, keeps the token and its rights,
  and preserves the file's contents and position. It has the `files` host effect and is
  unavailable in freestanding code.
- `modified_ns(ref FileAccess) -> fs.Error!i64` returns the held regular file's
  last modification time in signed Unix nanoseconds. It has the same rights,
  effects, cursor and error rules as `kind`. A nonregular file or time outside
  the representable range yields `Unavailable`. WASI preview 1 accepts only
  nonnegative times and can clamp dates before the epoch.
- `metadata(ref FileAccess) -> fs.Error!fs.Metadata` queries `modified_ns`
  then `size`, propagating the first failure. The record contains `size: u64`
  and `modified_ns: i64`. Concurrent writes can occur between queries.
- `resize(mut FileAccess, length: u64) -> fs.Error!void` cuts the file to `length` bytes, or
  grows it with zero bytes to that length, as POSIX `ftruncate` does. It fails with
  `NoWriteRight` without the write right, then `ResizeFailed`. It does not move the place
  where `read` and `write` go on. Under `--wasi`, Node on Windows cannot cut a file from
  `dir.append` (`ResizeFailed`).
- `close(FileAccess) -> fs.Error!void` consumes the token and fails with
  `CloseFailed` when the host reports an error. A `FileAccess` is affine like every
  token: a use after `close(move f)` is E160.
- `discard(FileAccess)` consumes the token and ignores the host's status, so a
  `defer` can call it.

A `FileAccess` is `MustConsume`: one that can reach an exit still open, an error path
included, is E331 ("Values that must be consumed"). A reader registers
`defer fs.discard(move file)` right after opening. A writer needs the status of
`close`, so it keeps the result of its writes, closes, then reports both, or
calls `discard` in a `catch` handler before it returns.

Natively a handle is a POSIX file descriptor (`O_CLOEXEC`; calls are retried on
`EINTR`); on Wasm it is a handle of the host (HOST-ABI.md); the interpreter makes
the native calls. The `host_path_open`, `host_file_read`, `host_file_write`,
`host_file_sync`, `host_file_modified_ns`, `host_file_size`, `host_file_kind`, `host_file_truncate`, `host_file_close` and `allocator_read_file` intrinsics and
`core.host.file_from_handle` and `file_handle` are reserved to `core.*`
modules (E204); `read_host_file` and `write_host_file` are removed (E204).
Fixtures: `tests/fixtures/host-file-stream.crk`,
`tests/fixtures/host-file-scope.crk`, `tests/fixtures/fs-metadata.crk`,
`tests/fixtures/fs-append.crk`, `tests/fixtures/fs-kind.crk`, `tests/fixtures/fs-read-exact.crk`, `tests/reject/host-file-*.crk`.

Why a file call failed. File and directory calls use `fs.Error` for the
cause. Strict replacement wraps that cause in `dir.ReplaceError` to identify
whether the name was published. The causes are shared by all four backends.

| `fs.Error` | Cause |
| --- | --- |
| `NotFound` | the path, or a directory on the way, does not exist |
| `PermissionDenied` | the system refuses access, a read-only file system included |
| `AlreadyExists` | `create_new` or `create_dir` on a path that names something |
| `IsDirectory` | a directory where a file is needed |
| `NotDirectory` | something else where a directory is needed |
| `NotEmpty` | `delete_dir` of a directory with entries, or `rename` onto one |
| `NotRegularFile` | a FIFO, socket or device opened beneath a `DirectoryAccess`; `fs.open_path` takes FIFOs and devices, and refuses a socket |
| `SymbolicLink` | a link in a path beneath a `DirectoryAccess`, or a loop of links |
| `InvalidPath` | a NUL byte, or a name longer than the system takes |
| `NoReadRight`, `NoWriteRight` | the token lacks the right; the host is not asked |
| `Unavailable` | the host gives the program no file access: no file system, no directories, or no working directory under `--wasi`; also an unavailable or indeterminate file kind query |
| `NotGranted` | only under `--wasi`: a path given to `open_path` is in no directory that the host gave |
| `SyncUnsupported` | the host cannot sync directories, as on Windows and Wasmtime under WASI |
| `ReadTooLarge` | the contents or the listing do not fit `space`, or pass 64 MiB |
| `OpenFailed`, `ReadFailed`, `WriteFailed`, `SyncFailed`, `SizeFailed`, `ResizeFailed`, `CloseFailed`, `CreateFailed`, `RenameFailed`, `DeleteFailed` | any other failure, by the step that failed |

`core:io` fails with `io.Error`: `NoInputRight`, `NoOutputRight`,
`InputTooLarge`, `InputFailed` and `OutputFailed`. The variants of `fs.Error`,
`io.Error` and `parse.Error` have different names, so one error enum may
include all three.

For LF-delimited bytes, `core:lines.reader(mut allocator, capacity)` allocates
one reader buffer. Zero capacity fails with `lines.Error.InvalidLineCapacity`.
A line can contain at most `capacity - 1` bytes before LF or EOF.
`lines.next_line(mut reader, mut source)` uses `lines.Source`, implemented for
`Stream` and `FileAccess`. The source's `fill` returns the bytes read and
returns zero only at EOF. The result is a `Line { start, end }` range,
`TooLong` after skipping through the next LF or EOF, or `End`. Borrow the
current range with `lines.line_bytes(ref reader, start, end)` until the next
advance. LF is omitted and all other bytes are retained. The reader also
returns a nonempty final line without LF. See [bounded lines](docs/reference/lines.md).

Fixtures: `tests/fixtures/host-file-causes.crk`, `tests/test_file_errors.py`,
`tests/test_dir_changes.py`.

Paths. `core:path` holds `path.Path`, a distinct type over `Buffer(u8)` that
only `path.parse(space: mut Allocator, raw: []u8) -> path.Error!Path` and `path.join`
create (`Path.wrap` elsewhere is E401). A Path is one or more names joined by
`/`; it has no parent, root, current-directory or empty segment, so it is
always relative and cannot name anything above its starting directory. `parse`
accepts one spelling and never rewrites it:

- an absolute path or a `..` segment fails with `path.Error.PathEscapes`, `path escapes directory`;
- an empty path, an empty segment (`a//b`, `a/`), `.`, a byte below 0x20
  (NUL included), `\`, `:` and invalid UTF-8 fail with
  `path.Error.InvalidSegment`, `invalid path segment`.

`path.join(space, base, rest)` appends one Path to another, `path.as_bytes`
borrows the joined bytes and `path.segments` iterates the names. For a path of the
host, as a user writes it, `path.folder(raw)` is the part before its last name (`.` when
there is none, `/` for one at the root) and `path.last(raw)` is that name; both borrow
`raw` and check nothing. The module is
plain Crank and behaves the same on all four backends
(`tests/pass/path.crk`, `tests/reject/path-forged.crk`).

Directories. `core:dir` reads and changes what is beneath a directory held as a
`core.host.DirectoryAccess`, a token like `FileAccess` (private `handle: i32` and `rights: u32`,
affine, E141 to construct). `Host.files` is one, `open_path` opens others. Nothing it
offers reaches outside that directory. That is said of names: a hard link or a bind
mount beneath it leads to what it stands for, and a folder that another process moves
away while it is open stays open and takes the program along.

- `read_only(ref DirectoryAccess) -> fs.Error!DirectoryAccess` gives the same directory as a token of its own
  that can only read, and so can all that is opened from it. A program that only reads
  passes this one on; the stronger token stays with the caller.
- `open_dir(ref DirectoryAccess, ref path.Path) -> fs.Error!DirectoryAccess` opens a directory beneath
  another, with the same rights.
- `open_read(ref DirectoryAccess, ref path.Path) -> fs.Error!FileAccess` opens an existing file with
  only the read right, for use through `core:fs`. `read_file(ref DirectoryAccess,
  space: mut Allocator, ref path.Path) -> fs.Error!Buffer(u8)` reads it whole.
- `create(ref DirectoryAccess, ref path.Path) -> fs.Error!FileAccess` creates the file or empties the
  one that is there. `create_new` is `create` for a path that must not exist: it fails
  with `AlreadyExists` if the path names anything, a symbolic link included, and
  leaves that untouched; the host decides in one step (`O_EXCL`).
  `append(ref DirectoryAccess, ref path.Path) -> fs.Error!FileAccess` creates the file or keeps what
  is there: each write goes to the end that the file has at that moment (`O_APPEND`), also
  when another program writes to it.
  `write_file(ref DirectoryAccess, ref path.Path, bytes: []u8) -> fs.Error!void` creates, writes
  and closes; a crash in between leaves part of the bytes.
- `replace_file(ref DirectoryAccess, ref path.Path, bytes: []u8) -> fs.Error!void` gives a file new
  contents in one step: at every moment, also after a crash, the path has all of the
  old bytes or all of the new ones. It writes a new file `.crank-XXXXXXXX.tmp` (eight
  hexadecimal digits, the first free number from one that the name and the contents decide)
  in the same directory, syncs and closes it, renames it over the path and syncs the directory. A
  failure before the rename removes the new file and leaves the old one as it was; a
  crash or a kill can leave the new file behind, whole or in part, with the permission bits
  of the old one. No later call uses, deletes or fails because of such a file: a program
  may delete it when no other one is replacing a file there. `SyncFailed` can also come after the
  rename: the new bytes are there, but may not last a power cut. The same holds, with no
  failure, for a host that cannot sync a directory; `dir.sync` tells. Only a regular file
  is replaced: a link fails with `SymbolicLink`, a directory with `IsDirectory` and anything else with
  `NotRegularFile`. The new file has the nine permission bits of the old one from the moment it is
  made, but not its owner, access lists or other hard links; where there was none it has the mode of a new file.
  WASI and Windows have no POSIX permission bits, so each result has the permissions of a new file.
  On Windows the new file inherits its access list from the folder. A read-only target is refused.
- [`replace_file_strict(ref DirectoryAccess, ref path.Path, bytes: []u8) -> dir.ReplaceError!void`](docs/reference/file-replacement.md)
  follows the same replacement and permission rules, with a required sync of
  the held parent directory before creating the temporary file. It then
  writes, syncs and closes the file, renames it and requires a final sync of
  that same directory. `BeforeRename { cause: fs.Error }` means this attempt
  did not publish, including when preflight reports `SyncUnsupported`.
  `Visible { cause: fs.Error }` means the rename succeeded but its durability
  is uncertain because the last sync failed. With exclusive writer access
  and a stable path, retry with identical bytes. Each retry repeats all
  steps. Only success confirms durability. An earlier publication can remain
  visible even if a retry fails before rename.
- `create_dir`, `delete_file` and `delete_dir` (an empty one) take a path, and
  `rename(ref DirectoryAccess, from: ref path.Path, to: ref path.Path)` moves a file or directory
  beneath the same one, over an existing file or empty directory. They act on a link
  itself, never on what it leads to.
- `sync(ref DirectoryAccess) -> fs.Error!void` waits until the names in the directory, those made,
  renamed and deleted, are on the disk, or fails with `SyncFailed` or `SyncUnsupported`.
- Without the read right the reading calls fail with `NoReadRight`, and without the write
  right the changing ones with `NoWriteRight`.
- `entries(ref DirectoryAccess, space: mut Allocator) -> fs.Error!Entries` lists the directory
  without `.` and `..`, sorted by name bytes, with both of its blocks in
  `space`. `count`, `name(list, i)` and `kind(list, i)` read it; a kind is
  `File`, `Directory`, `Link` or `Other`. A name is raw bytes and may be one
  `path.parse` refuses, such as `a\b`, `10:30.log` or one that is not UTF-8.
- `open_entry(ref DirectoryAccess, list: ref Entries, index: usize) -> fs.Error!FileAccess` opens
  the file at `index` of a listing for reading, and `open_entry_dir` with the same
  parameters opens the directory there, with the rights of the first argument. They take any
  name that the host listed, and are otherwise `open_read` and `open_dir`. The name comes from
  the listing, never from a text, so it cannot lead out. It is looked up again: an entry that another program
  removed since fails with `NotFound`, and one that it replaced with a link with `SymbolicLink`.
- `walk(space: mut Allocator, hidden: Hidden) -> fs.Error!Walk` goes over all files
  beneath a directory, and `next_file(ref DirectoryAccess, space: mut Allocator, mut Walk)
  -> fs.Error!Found` gives them one at a time: `File { file }` with its path from that
  directory, `Unread { folder, why }` for a directory that cannot be listed, after
  which the walk goes on, and at last `End`. The files of a directory come before
  those of the directories in it, both sorted by name bytes. Links and other kinds
  are passed over, and with `Hidden.Skip` the names that start with `.` too. The call
  itself fails when `space` is full, with `ReadTooLarge`, and when the directory of the
  walk cannot be listed, with the cause.
- `close(DirectoryAccess) -> fs.Error!void` consumes the token; `discard(DirectoryAccess)` does too and
  ignores the host's status. An unclosed one is E331, as for a `FileAccess`. Borrowed from
  `host`, `Host.files` is closed by no one.

[Cooperative writer locks](docs/reference/file-lock.md). `core:file_lock`
offers two protocols beneath a writable directory. All writers must agree
on one protocol and a stable, dedicated path separate from the data.

The marker protocol uses exclusive creation. Both `acquire` and
`release` take `(ref DirectoryAccess, ref path.Path)` and return `fs.Error!void`.
Acquisition creates the marker exclusively and closes the handle without
waiting for another writer. An occupied name gives `AlreadyExists`.
Only the successful writer should release the marker, once, by deleting it.
`discard` takes the same arguments and ignores release errors for use with
`defer`. No ownership check or automatic crash recovery occurs.

For a kernel lock, `try_lock(ref DirectoryAccess, ref path.Path)` returns
`file_lock.Error!file_lock.Lock`. It opens or creates a regular file without
truncating it and attempts an exclusive advisory lock without waiting for
a holder. A separate open contends even in the same process.
`file_lock.Error` includes `fs.Error`, `LockBusy` for contention and
`LockUnsupported` for an unavailable lock operation. There is no marker
fallback. The returned owner is linear (E331). `unlock(Lock) -> fs.Error!void`
consumes it even on close failure. `discard_lock(Lock)` consumes it and
ignores close errors. Neither removes the file.

The interpreter and native backend support this protocol on Linux and
macOS local filesystems with `flock` semantics. Windows and both Wasm
backends report `LockUnsupported` for a writable grant. The lock follows
the open file description until its last reference closes, including on
process death. Descriptors close on exec. An inherited or duplicated
reference can extend the lifetime. Replacing the lock file creates a
different object. Taking and releasing the lock never flush data or
directory entries and cannot repair interrupted writes.

The path is opened one name at a time, each relative to the directory before
it, and no symbolic link is followed, not even one that stays inside: it fails
with `SymbolicLink`. Every directory on the way must be
readable. Other failures are those of `core:fs`. Only regular files open: a
directory, FIFO, socket or device fails at once, so an entry in the tree cannot
stall a reader. A change opens the directory that holds the last name in the same way
and acts on that one name in it, so another program that puts a link in the place of a
name while the call runs cannot lead it outside.

Native and interpreter hosts use `openat` with `O_NOFOLLOW` on POSIX.
Windows hosts walk relative to a retained directory handle and reject
reparse points along the path. Both Wasm backends import the `env.dir_*`
calls (HOST-ABI.md). Node uses `/proc/self/fd` on Linux and the optional
[Node directory addon](HOST-ABI.md#node-directory-support-on-macos-and-windows)
on macOS and Windows. Without the addon, macOS supports opening a single
file for reading or writing, creating it or deleting its name directly
under `Host.files`. Other directory operations there and descriptor-relative
operations on Windows without the addon return `Unavailable`. Node on
other systems returns `Unavailable` for descriptor-relative operations.
The `host_dir_*` intrinsics and
`core.host.dir_from_handle` and `dir_handle` are reserved to `core.*` modules
(E204). Fixtures: `tests/fixtures/host-dir.crk`, `tests/fixtures/dir-walk.crk`, `tests/fixtures/dir-entry.crk`, `tests/reject/host-dir-*.crk`,
`tests/test_dir_capabilities.py`, `tests/test_dir_entries.py`, `tests/test_dir_changes.py`.

Files under `--wasi`. A `--wasi` module has the directories the host gives it.
`Host.files` is the one given under the name `.` or `/` (`wasmtime run --dir .
module.wasm`, or `--dir data::.`); without it `core:dir` fails with `Unavailable`, and
a directory given under another name is never used in its place. Beneath a `DirectoryAccess`
everything behaves as on every other backend, but for a directory that may not be
searched, opened as a file: there too the cause is `IsDirectory`.

A path given to `fs.open_path` or `dir.open_path` is in the given directory with the
longest name that starts it: with `--dir /srv/logs::/logs` the program opens
`/logs/monday.txt`. `.` names in front do not count, and `/`, if it is the only one,
also serves relative paths. A path in none of them fails with `NotGranted`, "the
host gives the program no access to this path". Other differences from a native build,
where a path is any path of the system:

| Path given to `open_path` | Native | `--wasi` |
| --- | --- | --- |
| an absolute path, or one that starts with `..` | opens | opens if the host gave a directory of that name, else `NotGranted` |
| `..` after that name, even one that stays inside | opens | `NotGranted` |
| a symbolic link on the way, or at the end | followed | `SymbolicLink` |
| a directory on the way that may be searched but not read | passed | `PermissionDenied` |
| more than 4095 bytes | `InvalidPath` | opens, one name at a time |
| a FIFO | waits for the other end | under Wasmtime also `ReadFailed` |
| a directory that may not be searched, opened as a file | `PermissionDenied` | `IsDirectory` |
| a socket | `NotRegularFile` | under Wasmtime `OpenFailed` |
| a name that is not UTF-8 | opens | under Wasmtime `InvalidPath` |

Wasmtime syncs files but no directory: `dir.sync` fails with `SyncUnsupported` there.

Every other cause gives the same `fs.Error` as natively, `AlreadyExists` of a
`create_new` over a link included. A name that another program replaces while it is
being opened is looked at again; after 16 such times the open fails with `OpenFailed`.
Under `node:wasi` this is not a sandbox if another program can change the directory.

A listing under Wasmtime has two limits of that host. One name that is not UTF-8
fails the whole listing with `ReadFailed`; no entry is left out in silence. And the
host fails when an entry goes away while it lists; the module then starts again, and
after 16 such starts the listing fails with `ReadFailed`. On every backend a directory
that keeps growing between the two calls of a listing fails with `ReadFailed` after
three attempts. Fixtures:
`tests/fixtures/wasi-files.crk`, `tests/test_wasi_files.py`.

Reading into an allocator. `read_stream` and `read_all` are
`allocator_read_stdin(mut space, failed, too_large)` and
`allocator_read_file(mut space, handle, failed, too_large)`: the host writes
straight into storage owned by `space`, with no temporary buffer and no second
copy. The last two arguments, reserved to `core.*` modules, are constructors of
one error enum and name the two ways a read can fail. Growth follows the allocator:

- Arena: an arena is a fixed bump region and nothing else allocates during
  the read, so the input is read into the arena's free tail and only the
  bytes read are committed. A read of `n` bytes charges `16 + n` rounded up
  to 16, the same as `buffer.reserve(u8, mut space, n)`; an empty input
  charges the 16-byte header. Nothing is copied and no block is abandoned:
  the waste is at most 15 padding bytes. If the tail fills before the input
  ends the read fails because the input is too large, the arena's remaining
  bytes and live count are unchanged, and the bytes written are zeroed. That
  read has taken one byte more than the tail holds; the rest stays unread.
- SystemAllocator: the block doubles from 4096 bytes on Wasm and from 1 MiB
  (lazily mapped) natively; each outgrown block is released before the next
  read. The result reports `capacity == len`; the block behind it is smaller
  than `max(first block, 2 * len)`, and growth copies fewer than `2 * len`
  bytes in total (none natively below 1 MiB).
- A native provider exposes no free tail: the input is read as for
  SystemAllocator, copied once into an exact provider block, and the
  temporary block is released.
On Wasm, `core.fs` imports each of `env.path_open`, `file_read`, `file_write`,
`file_sync`, `file_size`, `file_kind`, `file_truncate` and `file_close` (HOST-ABI.md) only when a program reaches the function that
uses it.
`buffer`, `buffer.fill`, `buffer.reserve`, `clone` and `slab_reserve` allocate from
the allocator they name. The system allocator has process/Wasm-instance
lifetime. A per-allocation 64 MiB ceiling provides predictable failure. Native
uses malloc/free; Wasm reuses released blocks of linear memory by size.
A program cannot supply an allocator of its own yet.

### Memory limit

`crank run`, `test` and `build` take `--memory-limit <bytes>`, one bound on
live heap bytes with the same outcome on the interpreter, native, Clang Wasm and
Direct Wasm. The value is an integer with an optional unit: `B`, `KiB`, `MiB`,
`GiB` (powers of 1024) or `KB`, `MB`, `GB` (powers of 1000), e.g. `64MiB`.

- Accounting: each live heap block is charged its request rounded up to a
  multiple of 16 bytes, from allocation until release; a reused larger free
  block is still charged its request. Heap-backed arena budgets count the same
  way. Reading standard input to its end goes into a 4096-byte first slab that doubles whenever it
  fills, so it is charged its slab schedule, including the old and new slab
  while it copies, and keeps the last slab.
- Failure: an allocation that would pass the bound fails with
  `mem.Error.OutOfMemory` at the allocating call, so it
  is handled by `try` or `catch` at that line like any other failure. Nothing
  traps and no failure is deferred.
- Wasm pages: on a Wasm target the limit fixes linear memory (initial = maximum)
  to `static_pages + ceil(2 * limit / 65536)` pages, at most 65536.
  `static_pages` is the module's own stack and static data as built, everything
  below its heap base rounded up to whole pages (Direct Wasm: the 64 KiB stack
  plus its data pool; Clang Wasm: the initial memory wasm-ld lays out for its
  64 KiB stack and data). The heap reserve doubles the limit because every live block also
  carries a 16-byte allocator header. The page count is recorded in
  `module.memory.json`.
- `--wasm-memory-pages N` is deprecated: it keeps its meaning (fix memory to N
  pages, with no byte accounting), prints a note pointing to `--memory-limit`,
  and combining it with `--memory-limit` is a usage error.

### Resource profiles

`crank build --profile hosted|bounded|freestanding` selects the resource
profile; `hosted` is the default.

- `bounded` is the hosted allocator under a fixed total, on every build
  target (`native`, `wasm` with either backend, `both`). It requires
  `--memory-limit`; without one, or with `--wasm-memory-pages` in its place
  (which fixes pages with no byte accounting), the build fails with E810. The
  emitted code is byte-identical to a hosted build with the same
  `--memory-limit`, so the bound and its failure behaviour are the ones in
  "Memory limit". The interpreter applies the same bound through
  `crank run|test --memory-limit`.
- `freestanding` prohibits host I/O and system allocation (`--target wasm`
  or `native`). A rejection is P001 and names the call chain from the entry
  point to the offending call, e.g. `call chain: main -> middle -> leaf -> print`.
  Destroying a value counts as a call of its `Cleanup` body and of those of the
  values it holds.
- Evidence: a bounded or freestanding build writes `module.profile.json`
  (format `unified.resource-profile.v1`). For `bounded` it names the
  profile, the targets, the provider set (`system`), the bound in bytes with
  what it covers per target (native: live heap bytes only, stack and static
  data outside; Wasm: live heap bytes inside fixed linear memory, with the page
  count), and the SHA-256 of each artifact. A hosted build removes a stale
  evidence file from its output directory.

## Host capability tokens

`core.host` holds the host capability tokens (stage 1 of
docs/STDLIB-DESIGN.md, branch `docs/design-stdlib`). A token is an affine value
of a `core.host` type whose fields are private: `Stream { handle: i32,
rights: u32 }`, and `Host { stdin, stdout, stderr: Stream, files: DirectoryAccess,
anywhere: AnywhereAccess, process: ProcessAccess }`.

- **One root.** `fn main(host: Host)` (or an entry-module C export, below)
  receives the only `Host`. The entry adapter rewrites it during module resolution to `fn main()` with a local
  minted by `core.host.mint`, which is `pub(package)` (E204 elsewhere). Every
  backend therefore sees an ordinary record value and behaves identically.
  `main` takes `()` or `(host: Host)`; any other parameter list is E143.
- **Test Hosts.** A root `test "name" (host: Host) { ... }` block receives its
  own `Host`, minted by the same adapter when the test runs, so tests reach
  `stdio`, `os.args` and `core.fs` the way `main` does. A test takes `()` or
  `(host: Host)`; any other parameter list is E143.
- **Not exportable.** A token in a parameter or result of a C export is E325.
  The one exception is a leading `host: Host` on one in the entry module: the
  host enters exports as it enters `main` and test blocks, so the same adapter
  mints it and removes it from the C signature.
- **Prelude.** `Host` and `stdio` are in scope in every non-core module
  without an import. `core.host` is loaded only when a module names one of them, so
  import-less sources, including the playground and `compile_source`, can
  declare `fn main(host: Host)`.
- **Unforgeable.** Outside `core.host` a token cannot be constructed (E141),
  cast (E141), compared (E141), have its fields read (E206) or be stored in
  `Buffer`, array or other element storage (E144), also inside a record or an enum
  payload of the element.
- **Affine.** A token is moved, never copied: a second use after `move` and an
  implicit copy are E160, as for owning values. Tokens own no storage, so they
  add no cleanup. `ref` borrows one; `host.stdin` borrows a leaf.
- **Rights only shrink.** `read_only` and `write_only` consume a `Stream` and
  return one with `rights & mask`; `can_read` and `can_write` inspect it.
  `take_stdin`, `take_stdout` and `take_stderr` consume the `Host` and yield
  one leaf. `core.net.take_grants_and_output(move host)` retains standard
  output, standard error and the independent network grant table when it consumes the
  host. No operation widens rights and no function returns a token from nothing.
- **`IO` migration.** `IO` has two private fields, `input: Stream` and
  `output: Stream` (the design's `in` and `out`; `in` is a keyword). Only
  `core.host` can fill or read them (E141, E206). `stdio(host)` fills them from the
  read right of `host.stdin` and the write right of `host.stdout`;
  `context_of(input: Stream, output: Stream)` takes two streams for good and keeps
  the rights they have. `io.read_all` and `io.write_all` use the handles of the bound
  `IO`: `with IO = host.context_of(move stdin, move stderr)` sends the output to standard
  error, and a stream without the right, as after `read_only(move stdout)`, fails with
  `io.Error.NoOutputRight` or `NoInputRight` before any host call. The compiled `IO`
  is an ordinary 16-byte record behind the hidden pointer of `using`.
  An `IO` value is moved like a token and binds one context. A function that declares
  `using IO` has it on loan: `context` cannot be copied, moved, passed or kept (E160).
  A task inherits no `IO` (E140, E302); it may bind one from streams moved into it.
  The literal `IO {}` is E141 everywhere outside `core.host`, including `main`, tests
  and root exports; a test that needs `IO` calls the code through `main` or an export
  that takes `Host`. There is no stream over memory yet, so a test cannot capture output.
  `print` stays capability-free as a diagnostic channel. One `print` comes out
  whole, also when several threads print at once.
- **Cost.** This slice adds no benchmark program: tokens are plain 8-byte
  records with no host call of their own, and programs that do not import
  `core.host` compile as before (`tools/bench/bench_changed.py` count gate against
  `dev`). A program that takes `Host` runs `mint` and `stdio` once at
  entry.

Fixtures: `tests/exit/host-capabilities.crk` (the corpus checks its
`// exit:` and `// output:` header), `tests/reject/host-*.crk`,
`tests/test_host_capabilities.py`.

### Typed errors

`error Name { Variant = "message", Other }` declares an error enum: variants
without payload or with named fields ("Errors that carry data"), each with an
optional static message (default `Name.Variant`); 1 to
65535 variants, no duplicate variant or message (E310). `E!T` is "a T or an E"
and E must be an error enum (E313). In a function returning `E!T`,
`fail` takes a value of E or of an error enum that E includes, a variant
constructor or any other expression of that type; a string is E316 and anything
else is E312. So `f() catch |why| { clean() fail why }` leaves with the error of
`f` whenever `try f()` could. `try` requires the
operand's error type to be the enclosing function's error type or one that its
enum includes. Anything else is E311. `error` is a reserved word.

An error enum may include others:

```text
error LoadError {
    include mem.Error,
    include fs.Error,
    BadHeader = "bad header",
}
```

- `include X` copies the variants of error enum X, with their messages, under
  the same names. Included blocks are numbered first, in order, and the enum's
  own variants after them, wherever the includes stand. X may itself include
  others, and may come from another module.
- An enum that arrives more than once, directly or through other enums, is there
  once, at its first place. So `include map.Error` and `include text.Error` bring
  one `OutOfMemory`, and adding `include mem.Error` changes nothing.
- `try` of an `X!U` is accepted in a function returning `LoadError!T`, also when
  X arrived through another include. The failure path adds the offset of X's
  block to the code, and nothing when that offset is 0; a block that a repeat
  split takes one more comparison per part. The success path is that of a
  same-type `try`.
- `match` arms and constructors name included variants as `LoadError.NotFound`,
  and `error_name` returns that name. A variant without a message keeps the
  default of the enum that declares it.
- Inclusion is one way: a `match` gets an `fs.Error` back.
- An operand that is not an error enum, a cycle, and a variant name that two
  enums declare are E310, as is a total above 65535. Messages are text, not identity: an
  included message may equal any other, so rewording one breaks no including
  enum. Only two variants declared in the same enum may not share one.
- `include` is a word only here, before an enum name on the same line; a variant
  may still be named `include`.

Running out of storage is one error, `mem.Error` of `base:mem`:

| Variant | Message | Fails with it |
| --- | --- | --- |
| `OutOfMemory` | `allocation failed` | `buffer`, `buffer.fill`, `buffer.reserve`, `buffer.grow`, `buffer.push`, `buffer.append`, `buffer.extend`, `clone`, `slab_reserve` and the functions of `core:byte_builder` that reserve, as `byte_builder.append_slice` |

A builtin that fails in a way of its own has an enum of its own:

| Enum | Variants and messages | Fails with it |
| --- | --- | --- |
| `mem.PopError` | `BufferEmpty` `buffer empty` | `buffer.pop` |
| `mem.SlabError` | `SlabFull` `slab full` | `slab_push` |
| `mem.ArenaError` | `mem.Error`, `InvalidArenaSize` `invalid arena size` | `arena`, `arena_from_slice`, `arena_from_address` |
| `host.Error` of `core:host` | `mem.Error`, `HostQueryFailed` `host query failed`, `VariableNotSet` `environment variable not set` | `os.args`, `os.env` |

A builtin's result is an `E!T` like that of any function: it can be stored, passed
on by a later `try` and matched by `catch |e|`. A `try` in a function whose enum
neither is nor includes the builtin's is E311, and the help names the include.
Only the bundled enum counts, not one with equal names.
Fixtures: `tests/pass/error-memory.crk`, `tests/pass/error-builtins.crk`, `tests/pass/error-include-diamond.crk`,
`tests/reject/error-memory-*.crk`,
`tests/reject/error-builtin-not-included.crk`.

The bundled modules that allocate or write into given space fail with few enums:

| Enum | Variants | Fails with it |
| --- | --- | --- |
| `mem.Error` | `OutOfMemory` | `core:owned_list`, `core:byte_builder`, `core:text_builder`, `format.drain_to_byte_builder`, `format.append_u64`, `path.join`, `pool.new` |
| `mem.PopError` | `BufferEmpty` | `owned_list.pop` |
| `utf8.Error` | `InvalidUtf8` | `utf8.validate`, `utf8_stream.finish`, `text.from_bytes`, `text_builder.finish` |
| `utf8_stream.Error` | `utf8.Error`, `StreamTooLong` | `utf8_stream.feed` |
| `text.Error` | `mem.Error`, `utf8.Error`, `IndexOutOfRange` | the rest of `core:text` |
| `key_map.Error` | `mem.Error`, `KeyNotFound`, `DuplicateKey`, `MapTooLarge` | `core:key_map`, `core:key_set` |
| `map.Error` | those of `key_map.Error`, `utf8.Error` | `core:map`, `core:set`, `config.parse` |
| `pool.Error` | `mem.Error`, `PoolFull`, `InvalidHandle` | the rest of `core:pool` |
| `path.Error` | `mem.Error`, `PathEscapes`, `InvalidSegment` | `path.parse` |
| `text_intern.Error` | `mem.Error`, `utf8.Error`, `InternerTooLarge`, `UnknownSymbol` | `core:text_intern` |
| `format.Error` | `NoRoom`, `InvalidScalar`, `FillNotAscii` | `core:format`; the first two are `format_digits.Error` |

`key_map.Error` and `map.Error` share their variants through `core:key_error`,
a small module that keeps `core:map` from loading `core:key_map`. Neither enum
includes the other: a function that tries calls of both modules includes both.

No name is declared by two public error enums of `core:`, so one error enum may
include any of them together (`tests/test_core_error_names.py`). A reason that several modules fail with
has one declaration in a small module that they include:

| Module | Variant | Included by |
| --- | --- | --- |
| `core:room_error` | `NoRoom` `output buffer full` | `format_digits`, `json`, `binary`, `regex`, `unicode`, `net_address`, `http_write`, `http_exchange` |
| `core:full_error` | `Full` `container full` | `deque`, `priority_queue`, `ordered_map`, `sync`, `listener`, `server` |
| `core:empty_error` | `Empty` `container empty` | `deque`, `sync` |
| `core:index_error` | `IndexOutOfRange` `index out of range` | `text`, `deque`, `bitset` |
| `core:missing_key_error` | `KeyNotFound` `key not found` | `key_error`, `ordered_map` |

`json.Error.NoRoom` and `format.Error.NoRoom` are thus two spellings of one
variant, and an enum may include both. `parse.Error.EmptyInput` (`empty input`) is
another failure and stays apart. Fixtures: `tests/pass/*-errors.crk`.

Other built-in functions fail with one of these enums: `closure_in` and `native_allocator` with
`mem.Error`, `int.checked_add`, `_sub`, `_mul` and `int.convert` with `number.Error`
(`core:number`), `os.args` and `os.env` with `host.Error`, `c.non_null` with
`c.Error` (`Null`). A call of a builtin needs no import; to write the name of its
enum, import the module.
Fixture: `tests/pass/builtin-errors.crk`.

There is no conversion between a string and an error enum. The text of an error
is `error_message(e)`.

`catch` may bind the error it caught:

```text
let size = parse_size(text) catch |e| size_for(e)
let file = open(path) catch |e| {
    match e {
        OpenError.Missing { return default_config() }
        OpenError.Denied { fail ConfigError.Unreadable }
    }
}
```

- `e` is an immutable value, visible only in the handler: the value of the
  error enum. Using it after the handler, or capturing it in a
  closure inside a fallback expression, is E314. A handler that never names it
  compiles to the same code as one without `|e|`.
- `catch |e| fallback` evaluates the fallback only on failure, like
  `catch fallback`. The fallback extends as far as it would there.
- `catch |e| { ... }` runs the block on failure. Every path through it must end
  in `fail`, `return`, `break`, `continue` or an endless loop; a block that can fall through is E314. It
  therefore may move an owner of the enclosing scope that later code also uses,
  unless the owner's type has a `Cleanup` impl (E332). The success value does not
  exist in the block, and leaving it releases live owners and runs `defer` calls
  as any other exit does.
- `catch { ... }` is the same block without the error, for a handler that does
  not read it. The rules of `catch |e| { ... }` hold: its statements give no
  fallback value, so `catch { 0 }` is E314; write `catch 0`.
- When the caught expression is `E!void` and the catch is the whole
  statement, as in `save() catch |e| { print(e) }`, the block may also reach its
  end: the failure is handled and the next statement runs, or the function ends
  as after any last statement. Such a block is judged like the body of an `if`:
  an owner it moves may not be used afterwards (E160), and a `MustConsume` or
  `Cleanup` value must be moved on both paths or on neither (E331, E332). A call
  with a value, even an ignored one, still needs a block that leaves.
- `catch fail x`, `catch return x`, `catch break` and `catch continue` leave at
  once on failure, without a block. Each means the block that holds just that
  statement, and each may follow `|e|`, as in `catch |e| fail wrap(e)`. The value
  after `fail` or `return` extends as far as a fallback would, and may hold such
  a `catch` itself. A bare `return` ends at the end of the line or before
  `)`, `]`, `,`, `{`, `}` or `;`. A label follows `break` or `continue` on its line,
  so the next statement starts on a new line or after `;`: `catch continue n += v` names a loop `n` (E109).
  The rules of a handler block hold: E314 outside the positions below, E106 and
  E109 for a jump without its loop.
- A catch that binds the error, has a block or leaves must be the first thing its statement evaluates: the value of a
  `let`, `return`, assignment or expression statement, an `if` condition, a
  `match` scrutinee or `for` sequence, the end of a range whose start is a
  literal, or an operand with only literals and
  variables the caught expression cannot write before it. Anywhere else,
  including a `while` condition and `defer`, is E314; bind the result with
  `let` first.

`error_message(e)` returns the static message of an error enum value and
`error_name(e)` its `Enum.Variant` name, both as `str` and without allocating.
Like every view of a `str`, `view(error_message(e))` may be bound, kept and returned.
The text is emitted only for the enums a program passes to them. Any other
argument is E103. Both names are reserved.

An error enum value is a `u32` code: variants are numbered from 1 in
declaration order and 0 means "no error". `E!T` is stored as
`{ code: u32, value: T }` on native C, Clang Wasm and Direct Wasm, and failure
is `code != 0`; the interpreter keeps the enum value itself. `E!i32` takes 8
bytes. No message is stored, copied or compared.

`main` may return `E!void` or `E!i32`. An unhandled error writes the variant's
static message and a newline and exits 1. The messages of an
error enum are emitted only when `main` returns it in the hosted profile or
the program passes it to `error_message`; no other program contains any message
bytes. "C exports" has the form an
error takes for a C or Wasm caller.

### Errors that carry data

A variant of an error enum may have named fields, so that the place and the
reason of a failure leave with the error and cannot be forgotten:

```text
error Refusal {
    include mem.Error,
    TooDeep = "nesting is too deep",
    Expected { token: u32, wanted: Word } = "unexpected text",
}

fn expect(p: mut Parser, wanted: Word) -> Refusal!void {
    if word(p) != wanted { fail Refusal.Expected { token: p.at, wanted } }
    p.at += 1
}
```

- The forms are those of enums: the literal gives every field once, and an arm
  names every field or writes `field: _`. A variant named without its fields is E190.
- A field is an integer, a float, a `bool` or an enum without payload, also an
  error enum. Text, views, raw pointers, buffers, records, arrays, distinct
  types and enums with a payload are E310. An error therefore owns and borrows nothing and is
  copied freely. A payload in parentheses is E310 too.
- The fields of one variant take at most 8 bytes together. A field counts the
  same on every target: `bool`, `i8` and `u8` 1 byte; `i16` and `u16` 2; `i32`,
  `u32`, `f32` and an enum 4; `i64`, `u64`, `usize` and `f64` 8. Nothing is added
  for alignment. More is E310. This is a limit of the
  implementation, not of the language. Write a position beside another field as
  `u32`, and keep larger details in a record that the caller passes as `mut`.
- `try`, `include` and `fail` of a caught error carry the data along unchanged.
- A field that is read back has exactly the value that was given: a negative
  integer, a large unsigned one and each bit of a float, also of a `NaN`.
- `==` compares the variant and then each field by the rule of its type, not the
  packed bits: `-0.0` equals `0.0`, and a `NaN` is not equal to itself.
- `error_message(e)` and `error_name(e)` ignore the data, and an error that
  leaves `main` prints its message only. `print(e)` shows the fields, as for any enum.
- Including an enum with data makes the outer enum one with data. `crank api`
  lists under a declaration the data that an include brings.
- A C caller gets the code only, and `module.h` says which variants have data.

An error without data has the form and cost described above. For an enum with
data, the data is packed into one word: `u32` if no variant takes more than 4
bytes, else `u64`. The fields lie in the order of their declaration from the
lowest bit up, with the sizes above and without padding between them. An integer
narrower than the word keeps its bits, an enum gives its tag, a float its IEEE
bits and a `bool` 0 or 1; the bits above the last field are zero. The word is the
same on every target. So `Expected { token: u32, wanted: Word }` is
`token | tag << 32`.

A failed `E!T` keeps the word where a success keeps the value:
`{ code: u32, union { value: T, data } }`. This makes `E!T` larger only when the
word needs more room or a stricter alignment than `T`. The value `e` of
`catch |e|` is not packed. It is stored as any enum with a payload: a tag of 4
bytes, then the largest variant with its usual alignment, where an enum takes 8
bytes. That is at most 16 bytes for numbers and `bool`, and at most 20 for
two enum fields. A call returns the value of a success, or the data of a
failure, in the same place: a register natively, the result global in Direct
Wasm, and the stored form in Clang Wasm.
Fixtures: `tests/pass/error-data*.crk`, `tests/exit/error-data-main.crk`,
`tests/reject/error-data-*.crk`.

## Modules and target contract

Crank is compiled ahead of time. There is no runtime `eval`, and no API, intrinsic or
host import that compiles or loads source or code at run time.

Selective imports (`import shapes.{area}`) name project files and resolve relative
to the importer. A bundled module is imported as a whole, `import "core:text"` or
`import "base:cleanup"`; selecting from one is E203. Only exported functions/types/enums/contexts are importable. A function declared
`pub(package) fn` in a bundled `core.*` module is importable only by other bundled
core modules (E204 elsewhere). Private names are qualified
by module identity. Cycles, missing exports, conflicts, and local/module-name
shadowing are rejected. Imports are resolved before type checking.

Imported code resolves declaration names only in its defining module, explicit
imports and builtins. It cannot reach entry-module declarations through the merged
program.

Collection imports are qualified: `import "core:text"` binds the namespace
`text` (or the name after `as`), functions are called as `text.from_bytes(b)`
and types written `text.Text`. `core:` and `base:` resolve only in the bundled
library, never beside the importer; `base:` admits only the freestanding
modules. Every build, under every profile, checks that no function of a
`base:` module reaches an
intrinsic backed by the OS, libc or the system heap; a violation is E740 with
the call chain (`CHECKED_BASE_MODULES` in `crank_lang/backends/shared/resource_profile.py`). `base:pool` and
`base:fixed_buffers` take their storage from an `allocator: mut Allocator` parameter,
so a freestanding program can keep them in a fixed region.
Malformed imports are E290, unknown collections E291, non-base modules E292,
namespace conflicts and shadowing E293, and a namespace used as a value or an
unbound namespace E294. Further roots are named with `--collection name=dir` or
the `[collections]` table of `crank.toml`; an invalid table is E296 (the
`[permissions]` table beside it is in "Permissions per library"). Enum
variants, match arms, record literals and type operands are qualified the same
way (`shapes.Shape.Circle(2)`, `shapes.Point { x: 1, y: 2 }`). `pub` makes
a declaration importable; `export` is accepted for functions and allocator
descriptors only (E002). `pub(package)` limits importers to the declaring file's directory, for a
constant, type alias or trait too (E204). See [collections](docs/reference/collections.md) for the design,
the migration from selective imports and the slices not yet implemented.

By default, or with `transitive = false` under `[resolution]`, Crank uses
the entry manifest's collection table. A command-line collection overrides
the manifest entry of the same name in this mode.
Each effective root must name a local directory. Empty paths, embedded NUL
and URLs are rejected. Crank never downloads a collection or resolves a
missing root from notes in `crank.lock`. Lock entries use root-relative
source paths with forward slashes and lowercase SHA-256 digests of the exact
file bytes. Paths cannot contain empty or hidden components, colons,
backslashes, NUL, tabs or line breaks. A recorded tree digest must agree
with the file list. A build verifies source bytes only for dependencies
it reads. When checking a locked import,
a file digest mismatch identifies the collection and relative path (E802).
`crank lock --check` leaves the lock unchanged and returns status 1 for a
stale lock or 2 for malformed input.

`crank lock --graph` reads local collection manifests breadth first,
in name order within each manifest. For each dependency it checks only
the declared root for `crank.toml`. A root without a manifest is a leaf.
An unrelated ancestor manifest cannot supply its dependencies or invalidate
that leaf. The exact spelling rule still applies in the root itself.
Each new walk probes the roots again, including former leaves. It reports
conflicting paths and missing roots without fetching packages or writing locks. It does not
change which collections a build can import. The
[graph reference](docs/guides/local-dependencies.md) describes tie breaking.

With `transitive = true` under `[resolution]` in the entry manifest, Crank
follows the same local walk and requires one consistent table for the
whole program. When present, `[resolution]` requires exactly one key,
the boolean `transitive`. A malformed setting is E414.
Paths are relative to the declaring manifest. All importers can use every
resolved name, including names reached only through another collection.
Repeated mappings of the same name to the same directory agree. Missing
roots, conflicting paths for one name and two explicit names for one
directory invalidate the union, even on unused branches. First discovery
orders diagnostics and grants no precedence. Manifest cycles terminate
at visited directories. Import cycles still fail with E201. Collection
overrides are rejected in this mode.

Each workspace member resolves independently. If the walk adds any name
absent from the entry's own table, the entry must supply `[permissions]`
or compilation fails with E414.
Only its grants, `allow-unsafe` and `allow-c` apply. Crank ignores nested
locks and pins the resolved names in the entry's format 1 lock, exactly
as for a manually flattened table. Changing an edge alone requires no
new pin if the effective table and pinned inputs stay the same.

[Workspace commands](docs/reference/workspace.md) accept repeated
`--member` options naming distinct paths from `[workspace].members`.
They process those members in manifest order, or all members by default.
Unknown or repeated selections fail before execution.
`crank workspace lock --check` verifies the selected locks without writing
them. It returns 0 for current locks, 1 for missing or stale locks and
2 if a member cannot be checked.

`crank build --reproduce-check` writes `build.json` and repeats the source
check and build in a fresh temporary directory. The two copies of
`build.json` must match byte for byte, including the compiler and source
digests, lock identity, recorded tool versions, flags and output digests.
Each build's output digests must match its actual artifacts. On macOS the
repeat links with the original destination's library install name and
debug object paths. The check excludes the machine-specific make rule
`module.d` and link receipt `module.native.json`, and never runs commands from
`build.json`. A mismatch fails the command with E817. Only the first build's
output remains.

Source files end in `.crk`, and an import of `name` resolves `name.crk`, or the file
of the module for the target.

### Files for one target

A module may have a file per target instead of one plain file: `os.native.crk` and
`os.wasm.crk` both serve `import os.{name}`. The targets are the words of
`crank build --target`; a `--wasi` build is for `wasm`. There is no conditional
compilation inside a file.

- Exactly one file serves a target. A module without a file for the selected target is
  **E297**, which names the files that exist. A plain `os.crk` serves every target, so
  beside a file for one target it is **E298**, whichever target is selected.
- All files of a module declare the same interface, and the compiler compares them
  whenever it reads one (**E299**, with both declarations): each exported declaration,
  each private one that an exported one names, with the values of constants, and the
  `impl` blocks of these types. Parameter names count; layout, comments, order, import
  names, bodies and other private declarations do not. What the compiler infers from
  a body, such as the parameter that a returned view borrows from, is not compared: each
  target is checked with its own file.
- `crank check` checks such a program for every target, so no file goes unchecked, and
  says so; `--target` selects one. Checked for native, it may use C. `crank run` and
  `crank test` take the files of their `--backend`, and the interpreter those for native.
  `ast`, `ir` and `effects` take `--target`, by default native.
- One build has the files of one target: `crank build` needs `--target native` or
  `--target wasm` for such a program, and a backend refuses a program that was checked
  with the files of another target.
- An entry file such as `os.wasm.crk` selects its own target; another one is E297.
- `--target windows-msvc` on `check`, `ast`, `ir`, `effects` and `build --emit c` names a
  platform of the native target: the files read are those for native, and the import of
  a `core:` module whose runtime that platform lacks is **E208**, at the import in the program's own source; reached through other
  `core:` modules, the message names them in order. If the bundled module itself is the entry file, E208 and E209
  point to its module declaration. Without a platform
  target, `--emit c` leaves platform checks to the C compiler.

Source identifiers beginning with `m` followed by digits and `__` are
reserved for compiler-generated names (E207); this closes forged private-symbol
access and is a source-compatibility restriction.

Ordinary record fields are public by default. `private name: T` makes a field
accessible only to code defined in the declaring module. A field literally named
`private` remains legal (`private: i32`). Private markers on contexts or enum
variants are rejected. A record with any private field can be constructed only in
its defining module; exported factory functions provide controlled construction.
External access, mutation, borrowing and deferred access to a private field produce
E206. Structural equality, `assert_equal` and printing are also rejected outside the
module when the value's type graph reaches a private field. Whole-value copying,
moving, passing, returning, storing and automatic destruction remain legal.

Generic functions retain their defining module's authority after specialization;
generic data instances retain the template's defining module. Supplying another
module's type as a type argument grants no private access. These rules are checked
before lowering and add no runtime representation or calling-convention changes.

Both execution paths consume concrete structured typed IR. Checked matches lower
to ordinary scoped bindings and branches before ownership, origin, and liveness
analysis. Target-independent storage schemas drive C declarations. Explicit native64 and
wasm32 layouts describe sizes, alignments, field offsets, and physical array strides.
Generated C asserts these layouts, including primitive and pointer ABI assumptions;
native targets require 8-byte pointer size/alignment. `module.layouts.json` records
both modeled layouts, without defining a public aggregate ABI. Empty arrays retain
one physical sentinel element, and empty records retain one byte.

Immutable numeric operation plans specify arithmetic and cast checks before C
emission. Shift counts must be nonnegative and smaller than the operand bit width.
Integer left shifts use checked multiplication; signed right shifts are arithmetic.
Integer division and remainder trap on a zero divisor. `f32` and `f64` arithmetic
follows IEEE 754 and never traps: `x / 0.0` is an infinity with the sign of `x`
times the sign of the zero, `0.0 / 0.0` is NaN, NaN operands give NaN, and signed
zeros are preserved. The interpreter, native, Clang Wasm and Direct Wasm agree,
and all print a NaN as `nan`. Casting a NaN or an infinity to an integer traps.
Access plans specify ordered index/range guards. Evaluation recipes sequence eager
operands and constructors, stage owning arguments until all arguments finish,
capture assignment destinations and original values before the RHS, capture returns
before cleanup, and keep short-circuit RHS work inside its branch. Move recipes
capture the value before clearing its owning source.

Typed destruction plans specify buffer release, success-only error payload cleanup,
forward array traversal, reverse record fields, and active enum payload cleanup.
A lexical scheduler orders nested scope exits, reverse deferred calls before reverse
owners, and temporary release. Exit emission does not consume scope registrations,
so multiple control-flow paths can share the same cleanup policy.

The C backend renders these plans and still handles structured control flow,
capability arguments, and intrinsic operations. The plans are per-operation recipes,
not a complete target-independent lowered program. Clang emits native or core Wasm.
There is no SSA optimization pipeline or custom native debug backend.

`crank build --emit c` writes `module.c`, `module.h` and a make dependency file for
another build to compile: C11 for GCC 13 or newer and Clang, where only the exports
of `module.h` are stable names (docs/guides/calling-crank.md).

`export extern "C" fn` ("C exports") is the only way to give C or a Wasm host a
function; `export fn` and `pub fn` only let another module import it, in the entry
module too. `module.json` lists the C exports with their signatures. This is not
a WIT / Component Model ABI.

`main` accepts no parameters or context and returns void/i32/E!void/E!i32. Integers
become exit status; returned errors print a message and exit 1. Wasm exposes an
adapter named `uni_run`. Primitive widths and overflow semantics match both
backends; `usize` is fixed at 64 bits. Runtime traps fail the process/guest.

Exit status of a trap: `crank run` exits 1 after a trap on every backend (interpreter,
native, Wasm, Direct Wasm), with the trap report on stderr. A native executable started
directly has no such wrapper: it ends by the signal of its trap instruction (`SIGILL` on
x86-64 and AArch64, so a shell shows 132), and a Wasm module traps with `unreachable`,
which its host turns into a status. A status of 1 alone therefore does not tell a trap
from a returned error; the report on stderr does.

### Fixed array indexes after signed guards

A compiled fixed-array access `a[i as usize]` may omit its element bounds
check when ordinary signed comparisons establish both inclusive endpoints for
the same plain binding `i`. For example, after
`if i < 0 or i >= 4 { return }`, the remaining path establishes
`0 <= i <= 3`. Both endpoints must hold on the path to the access, and the
whole interval must fit between zero and `a.len - 1`. The conversion of
every value in that interval to `usize` preserves its value.

Only comparisons against representable integer literals of the original
signed type supply these endpoints. Negation and short circuiting only
establish comparisons forced by the path actually evaluated. Assignment and
any operation that can change the binding invalidate its endpoints.
A binding whose address may be taken cannot supply this proof, and a guard
for another binding supplies no endpoint. The access must use the original
binding through the ordinary `as usize` conversion. Arithmetic, calls and
other casts do not qualify. Guard and conversion evaluation keep their normal
order and trap behavior.

### Trap reports

A hosted build without `--release` names a failed check before it traps, on every
backend: `file:line:col: error[CODE]: message`. A native program writes the line
to stderr. A Wasm module leaves it in memory for the host, and `crank run` and
`crank test` print it (HOST-ABI.md, "Trap reports"); with `--wasi` the module
writes it to stderr itself. The code and position are the interpreter's for the
same fault; the message may leave out the offending value. An index or slice bound
is evaluated before it is checked, so `s[i - 6]` with `i < 6` and an
overflowing `s[a..a + n]` report R002 at the arithmetic, not R004. Standard output printed before the trap is
flushed first, except in a native library with C exports ("C exports"). The process still ends by the trap signal, the module by a Wasm
trap. Release, freestanding
and `--no-trap` builds contain no report and no source path, apart from the line
without a position of a stack overflow ("Call depth"), and except that a native
library with C exports reports in `--release` too: there a path starts at the
directory of the root file ("C exports"). Checks inside the
runtime itself carry no code (a C callback entered outside
a foreign call, a corrupted block). Native builds from a `CEmissionSession`
also carry none: a reused function body may have moved to other lines.

### Call depth

The interpreter traps with R011 when a call would be the 1001st one active, counting
`main`, or when the bodies of the active calls nest so deeply that together they take more
than three million Python frames: about 600 nested statements in each of 1000 calls. Compiled backends have no counter: they reach that depth on functions
with small frames, and how far they go beyond it depends on frame size and on
the host's stack. In a hosted Linux executable on x86-64 or AArch64, debug or
release, and in a native test on the same hosts, running out of stack on
the main thread or on a pool worker writes `error[R011]: Stack overflow` and
aborts like any other trap. A debug build puts the place of the function that
overflowed in front (`main.crk:1:1: error[R011]: Stack overflow`); a release
build names no source. Programs with C imports report it too, except in C for
another build system (`--emit c`). A `SIGSEGV` handler that a C library
installed before `main` is kept, and then the program has no watch. Static,
`--no-trap` and AddressSanitizer builds end with the plain segmentation fault,
as does a frame large enough to step past the guard below its stack.

On macOS and Windows, `crank test` reports R011 without a source location when the main
thread of an isolated native test exhausts its stack. This watch does not
cover pool workers, standalone executables or AddressSanitizer builds.

Both Wasm backends give the same line when their stack in linear memory or the
engine's call stack runs out. A release Clang Wasm module is told apart only in the
second case. How large the stack in linear memory is, and when a debug Clang module
has a larger one, is in HOST-ABI.md. A program that recurses deeper than 1000 calls is therefore
not portable across backends.

A function that calls itself on every path is E712 at the function, on every
backend, since no call of it can return. So is a cycle of functions in which each
calls the next on every path: `ping` calls `pong` and `pong` calls `ping` is E712
at the first of them, and the message names the cycle (`ping -> pong -> ping`).
The rule is per specialised function. It holds only when no path can end first: a `return`,
an error propagated by `try`, an `assert`, a conditional operand, a loop body that
may not run and an endless loop without the call all keep the function legal.

### Tests

`crank test FILE` runs the root file's `test "name" { ... }` blocks in order.
A test passes when its body returns. `test "name" traps index_out_of_bounds { ... }` passes only
when its body traps with that trap; another trap, any other end or a normal return
fails it and the report says which, by code. The name must be one of a trap that
every backend reports:

| Name | Code | Trap |
|---|---|---|
| `integer_overflow` | R002 | an integer result or conversion outside its type |
| `index_out_of_bounds` | R004 | an index or range outside its storage |
| `division_by_zero` | R005 | an integer division or remainder by zero |
| `wrong_variant` | R006 | an enum payload read under another variant |
| `invalid_shift` | R007 | a shift or rotate count outside the width |
| `identities_exhausted` | R009 | `identity_token` has no unused token left |
| `assertion_failed` | R010 | a failed `assert` or `assert_equal` |
| `stack_overflow` | R011 | the call stack is exhausted |
| `invalid_pointer` | R030 | an access through a pointer with no allocation |
| `pointer_out_of_bounds` | R031 | a pointer offset outside its allocation |

Any other name, and a code such as `R004`, is E717, as the other traps are
interpreter limits and interpreter-only checks. `traps` follows the
`(host: Host)` parameter when there is one and is not a reserved word. A stack
overflow has no code in a native program with C imports (Call depth), so
`traps stack_overflow` fails there.

Tests of a program that calls C run with `--backend native` and the options
`--foreign-object PATH` and `--link-library NAME` of `crank build`. The tests are
a shared library, so the code of an object or archive must be position-independent
(`-fPIC`). The interpreter and Wasm cannot call C, so `--backend all` refuses them.

A test may use `try` on any error union, whatever its error type. The first error ends the test: owners are released and `defer` calls run as
on any error return, then the test fails with the position of the `try` and the
`Enum.Variant` name of the error
(`main.crk:12:17: error: LineError.BadLevel`). It is an error, not a trap, so it
fails a `traps` test too. `try` inside a closure belongs to the closure, and
`fail` in a test stays E151: use `assert`. A test without `try` compiles as before.

A test that returns with more live allocations (`live_allocations()`) than it began
with fails on every backend: `leaked 2 allocations (96 bytes)`. The bytes are the
lost heap blocks, each rounded to 16; the interpreter always knows them, a compiled
backend only under `--memory-limit`. A test that traps, fails a `try` or should have
trapped is not judged, as its end is already decided and a trap releases nothing.
No allocation is live before a test, so a count that ends lower means storage was
released twice, which only a fault can do: `released 1 allocation more than it made`.
An allocator that notices the second release traps there instead.
Ownership frees every allocation of safe code, whatever exit it takes, so a leak comes
from unsafe code that overwrites an owner, such as a raw write into the backing of a
live `arena_from_slice` region, which the interpreter stops with R035, or from a
compiler fault. Storage that C code allocates for itself is not counted. Constants and
string literals are static and never counted. Only a build with tests has the two
functions the runner reads the counters through.

`--filter TEXT` runs only the tests whose name contains TEXT and says how many it
selected; no match is an error with a nonzero status. `--backend` selects the
interpreter (the default), `native`, `wasm`, `direct-wasm` or `all` four. Under
`all`, a program that Direct Wasm cannot lower (W001) prints `SKIP [direct-wasm]`
with the reason and does not fail the run.

`--coverage` (with `--backend interpreter` or `all`, from the interpreter's pass) reports the statement lines of your modules that the
selected tests ran: a summary line, then each file with its count and the lines that
did not run, and the same under `coverage` in `--json`. A line counts when it starts
a statement, a `defer` or a match arm of a function or test of the checked program;
`base:` and `core:` modules are left out. A `defer` line runs when its block ends and
an arm line when the arm is chosen. `branches: x/y` counts the two sides of every `if`
(`then`, and `else` also where none is written), every arm of a `match` with more
than one, the sides of every loop and of every `and` and `or`; the sides that no test
took are listed after their line. An arm is `LINE arm`, at the line of the arm itself,
the wildcard included. A loop has `loop` (its body ran) and, for a `while`, `exit` (its
condition was false; `while true` has none) or, for a `for`, `skip` (it ran no item).
An operator at column C has `and@C right` (the right operand was evaluated) and
`and@C short` (it was not), and likewise for `or`. A `try` and a `catch` at column C
have `try@C error` (the error left the function, or the fallback or handler ran) and
`try@C value`, and likewise `catch@C`.

With `--backend native`, `--native-coverage` counts user lines at entry to
emitted statement sites. Each line counts once across the selected tests,
including hits before a trap. The total includes emitted statements in
unselected tests. Bundled modules do not count. The native report omits
separate match-arm and defer sites and branch outcomes. Lowering may change
which lines appear. Under `--json`, `native_coverage` lists covered and total
lines and each file's missed lines. This mode requires one instrumented C
unit, an isolated process per test and a host bitmap outside the guest
memory limit (one byte per instrumented line, at least one byte). It cannot
be combined with `--docs`.

Tests are isolated, so a trap, a hang or a crash fails only its own test: the
interpreter gives each test a fresh state, step budget and output limit, native
runs each in a forked process, and Wasm gives each a fresh instance.
`--steps N` sets the interpreter budget per test (default 200000 steps).
Exhaustion fails that test with R001. For `--backend native`, `wasm`,
`direct-wasm` or `all`, `--compiled-timeout-ms MS` sets the wall-clock wait
for each compiled test result (1–2147483647 ms, default 15000). The wait
can include host startup and excludes compilation. A timeout fails even a
test expecting a trap. Later tests still run. The two budgets apply
independently with `all`. An interpreter-only run rejects the compiled
timeout. Documentation tests inherit these budgets. The compiled timeout
does not apply to a documentation example's `main`.

Standard input is empty on compiled backends. The run ends
with the number passed per backend and one line per failed test with its
position, name, backend and reason; the status is nonzero if any test failed.

`crank test FILE` also runs the examples in the `///` comments of FILE after its
tests, unless `--filter` or `--json` is given. `crank test PATH --docs` runs documentation examples instead: the fenced blocks
whose info string is `crk test`, in a `.md` document, in the `///` comments of a
`.crk` file, or in every such file under a folder. An example with a `main` is
run, one with `test` blocks has them run, and any other is only checked;
`crk test no-run` is only checked whatever it holds. The output of a run is
compared with the `text` block that directly follows the example, or else with
its `// output: ...` comments in order; without either the run only has to
succeed. An `input` block directly after the example, before the `text` block,
is what the program reads; without one it reads nothing. A `// file: name.crk` line starts another file of the same block; the last file is
the program, and the `.crk` files in the folder of the document are beside it,
so an example can import either. Each example is a root file of its own, run by the interpreter; `--backend`
runs it on that backend as well, and `all` on the four. A
diagnostic names the line of the document. A plain `crk` block is not an
example, since most are fragments. `--filter TEXT` keeps the examples whose `FILE:LINE` contains it.
`--json` prints one object instead: `ok`,
`passed`, `total` and, for each example, its `file`, `line`, `actions`, `ok` and
`reason`. The status is 1 when an example fails, so
`./crank test docs --docs` is the command for CI.

```crk test
fn area(width: i32, height: i32) -> i32 { return width * height }

fn main() {
    print("area:", area(3, 4))
}

test "area" { assert(area(2, 5) == 10) }
```

```text
area: 12
```

Only the root file's tests exist in a program. A `test` block of an imported
module is parsed, so a syntax error in it is reported when the module is imported,
but it is not checked, lowered or compiled: it adds no function, specialisation or
byte to any backend, and a type error in it is reported only when that module is
the root of `crank check` or `crank test`. The root file's own tests are
compiled only by `crank test`; `crank build` and `crank run` leave them out on
every backend. A program without tests is unchanged.

Fixtures: `tests/fixtures/test-traps.crk`, `tests/fixtures/test-failures.crk`,
`tests/fixtures/test-try-failures.crk`, `tests/fixtures/test-leaks.crk`, `tests/pass/test-try.crk`,
`tests/pass/test-leaks.crk`, `tests/reject/test-try-*.crk`,
`tests/reject/test-trap-*.crk`, `tests/test_test_runner.py`, `tests/test_imported_tests.py`.

## Project budgets

The optional [`[budgets]` table](docs/guides/project-budgets.md) in the entry
project's `crank.toml` accepts nonnegative integers for `max-file-lines`,
`max-function-lines`, `max-unsafe-blocks` and `max-retained-checks`. Unknown
keys and invalid values are E414. Only `crank check --budgets` enforces
the limits. A value equal to a limit passes. Source counts cover the
project files loaded for the selected target. Retained checks count native
element access sites by the rules of `crank bounds`. These limits do not
change which runtime checks a program performs.

## Permissions per library

The nearest `crank.toml` at or above the entry file may limit what each library
of a program touches:

```toml
[permissions]
project = ["files", "output", "extern", "unsafe"]
codec = []
```

| Name | Covers |
| --- | --- |
| `files` | `core:dir` beneath a `DirectoryAccess`, `core:fs` on an open file |
| `anywhere` | `fs.open_path`, `fs.read_path`, `dir.open_path`: what any path of the host names |
| `process` | `process.run`, `process.start`, `run_limited`, `run_timeout`, `run_env_timeout` and `run_group_timeout` start another program of the host (`core:process`) |
| `network` | Request, claim, read, write or release the host-granted connection (`core:net`) |
| `listen` | Take the listener that the launcher bound, accept a client, and move a connection into or out of its table (`core:listener`); hold a server (`core:server`); the transfers on a client are `network` |
| `random` | `random.fill`: filling a mutable byte slice from the host random source (`core:random`) |
| `input` | standard input |
| `output` | standard output and error, `print` included |
| `args`, `env` | `os.args`, `os.env` |
| `clock` | reading the clock, also by `time.cancel_after` |
| `threads` | making an executor that uses threads, `task.parallel(host)` |
| `extern` | any call into C, any native allocator, and every object or library given to the build |
| `unsafe` | any `unsafe` block |

- A library is a name in the resolved collection table. The import decides what it owns:
  `"codec:bits"` belongs to `codec`, also through a symbolic link, and a module
  found beside its importer belongs to the library of the importer. `project` owns
  the entry file and what it imports that way or with `project:`. `base:` and
  `core:` take no line: what they do counts for the code that calls them.
- A module without a certain owner is E414: one that two libraries import as
  theirs, or a file below the directory of one library that is imported as part of
  another or of `project`.
- **With the table, every library is limited, `project` included.** A missing line
  is an empty list. Without the table nothing is limited.
- A library uses everything its reachable code can reach through the functions it
  names: a call, a spawned task, a function value, a C callback or a closure it
  writes, and the `Cleanup` body of a value it may destroy. More than its list allows
  is **E410**, with the call chain.
- A call that a library makes through a parameter (a `ref fn`, `fn` or `own fn`
  value, or a trait method or `Cleanup` body of a type parameter) counts for the code
  that supplied the closure, the function or the type, not for the library.
- Reachable means from `main`, an export, a C callback or a test. A branch that
  never runs counts. Code that only tests reach does not count for `project`, and
  `crank test` does not limit `project` at all; libraries stay limited.
- A bad table is **E414**: an unknown permission or library, a line for `base` or
  `core`, a duplicate, a wrong type, or a `crank.toml` that does not parse, is not a
  readable file or is spelled in another case (`Crank.toml`). So is a
  table other than `[collections]`, `[package]`, `[workspace]`, `[build]`, `[target]`,
  `[budgets]`, `[resolution]` and `[permissions]`, because a misspelled
  `[permission]` would limit nothing.
- The check runs once, on the lowered program: the four backends report the same
  error, and an accepted program has the same output bytes as without the table.
  An edited table is a new input of the incremental sessions and of the language
  server.
- `crank fix permissions ENTRY...` writes the table that the programs need today
  into their `crank.toml`, next to the entry file when there is none, with a line
  for every library. It never changes an existing table and takes `--check` and
  `--diff`.

**The check fails closed.** What it cannot follow is refused, never allowed: a
builtin or a syntax form it has no entry for is E410 under every list. Where it
cannot tell whether a library or its caller made a choice, both answer for it, so
it may refuse a library that only forwards: a generic library function that passes
`Box(T)`, or `T` beside another type, to a second generic function answers for what
the methods of `T` do, and so does a generic function with a `ref fn` parameter
that passes `T` on.

**What it cannot promise.**

- `extern`: C can do anything, even at load time without a call. The list says
  that C is used, never what it does.
- `unsafe`: a wrong pointer can break any rule, this one included. The strong
  promise holds only when no list contains `extern` or `unsafe`.
- Hard links: two names of one file are two modules, each with the owner that its
  import gives it.
- Which file: `files` is yes or no. The token a library receives limits where, and
  without `anywhere` every token leads to the working directory or beneath it.
- Resources and secrets: a library with `[]` can still loop forever, trap, use
  memory or return a secret. A bug in the compiler or in `core:` stays a bug.

## C inputs of a library

A named root may bring C: objects and archives in its own folder, and libraries of the
system. It lists them in `c-inputs.toml`, directly in that folder:

```toml
[[system]]                       # a library of the system
name = "ssl"
soname = ["libssl.so.3"]         # the versions the library was written for
version = "3"
license = "Apache-2.0"

[[file]]                         # an object or archive in this folder
path = "lib/x86_64-linux/fast.a"
target = "x86_64-linux"
version = "1.4.2"
license = "MIT"
```

- All keys are required and there are no others. `path` is relative, with forward
  slashes, without `..`, a hidden part or a link that leaves the folder, and names a
  regular `.o` or `.a`. The files of a library have at most 256 MiB together.
  `license` is an SPDX expression. Compiler flags, linker options, search paths, scripts,
  bitcode and C sources cannot be given. A bad file is **E823**.
- **Accepting it.** The program lists the library under `allow-c` in `[package]` of its
  own `crank.toml`. Without that, the import that reaches the library is **E805**: the
  message lists every C input with version and license, and the help is the line to
  write. `allow-unsafe` does not include `allow-c`, nor the reverse. A `crank.toml` of a
  library accepts nothing. A program without a `crank.toml` cannot use such a library.
- **Libraries of libraries.** The same holds for a library that only another library
  imports: the message names the chain of imports, and only the program can accept it. A
  library that no import reaches links nothing.
- **Permissions.** With a `[permissions]` table the library needs `extern`, whether C is
  called or not (E410). Linking asks nothing of `project`; code of `project` that can
  reach a call into C needs `extern` as for any call. `--foreign-object`,
  `--foreign-bitcode` and `--link-library` still count for `project`.
- **Lock.** `crank.lock` pins `c-inputs.toml` and each file it names, for all targets. A
  missing or different one is E802, also with `--unlocked`. `crank lock` checks the
  objects of all targets, and prints each C input that is new or changed, the names of the
  C library that it replaces, and the `allow-c` line where it is missing. For a system
  library the lock pins the entry, not the file.
- **System libraries.** On Linux the build asks the compiler driver for `libNAME.so`
  and requires its ELF SONAME in `soname`. On macOS the build opens
  `usr/lib/libNAME.tbd` in the active SDK selected by an absolute `SDKROOT` or
  `xcrun`. The main stub must name one dylib under `/usr/lib`. Its basename,
  for example `libsqlite3.dylib`, must be in `soname`. Windows x64 accepts
  `name = "sqlite3"` with `winsqlite3.dll` in `soname`. It reads
  `Lib/<version>/um/x64/winsqlite3.lib` under the absolute `WindowsSdkDir`,
  using the four-part `WindowsSDKVersion` selected by Visual Studio. The build
  uses `dumpbin` to check the x64 short imports for that DLL. One manifest
  may list all three host names. The linker receives the exact shared object,
  SDK stub or import library. A missing file, unavailable SDK or inspection
  tool, unreadable stub, incompatible import or name mismatch is **E824**. A static
  archive cannot substitute for a system library. The special name `c` stands
  for libc and needs no `soname`. On macOS it selects `libSystem.tbd`.
  A system library that two libraries name is linked once and must satisfy both.
- **What an object may hold.** Only sections on a list: code, constants, data, thread
  storage, constructors and destructors (`.init_array`, `.fini_array`), unwind and debug
  information, notes, and sections named as a C identifier. Any other is E823, so an
  object cannot ask for a further library or option (`.deplibs`, `.linker-options`),
  another program loader (`.interp`), code before the constructors (`.preinit_array`,
  `.init`), text in the output of the build (`.gnu.warning`) or link-time bytecode. An
  executable stack and memory that is writable and executable are E823 as well. The
  linker gets an archive made from the checked members, not the given one.
- **One definition.** E823 if a global symbol of an object is `main`, `_start`,
  `__libc_start_main` or another name of the program's start and stack check, a name of the
  Crank runtime (`uni_`, `UNI_`, `u_function_`, `crank_`) or of the linker; or if another
  C input, a library of the system or the program itself defines it too, weak or not. An
  object may replace functions of the C library, as an allocator does: `crank lock` prints
  those names, and `build.json` and `crank sbom` list them.
- **Order.** Inputs given by options come first, then those of each library, a library
  before the libraries it imports, in the order of its file. System libraries come after
  all objects.
- **Targets.** Native Linux on x86-64 and ARM64 accepts files and system libraries.
  Native macOS on x86-64 and ARM64 accepts system libraries only. Native Windows
  x64 accepts only the system library `sqlite3`. A `[[file]]` on macOS or
  Windows, or another system library on Windows, gives E212 at the import.
  So does any C input on other hosts, the interpreter or Wasm.
  On Linux a library with files but none for the target
  gives E824. `--emit c`, `--native-artifact static`, freestanding builds and
  standalone comparison sessions refuse such a library.
- **Incremental native builds.** On hosted Linux, `build --watch
  --watch-compiler incremental` can reuse checked modules with pinned C
  inputs. The watcher checks the lock and current manifests on each round.
  It can join private C function declarations in dependencies with
  supported entry exports. An explicit `--library-name` determines the
  exported trap and error helper names. A change to that option invalidates
  the watcher's module store so it checks symbol collisions again.
  Dependency imports can take scalar values or read-only or mutable slices
  of numeric C scalars and return a scalar or void. Each module can also
  import functions that accept or return supported records by value or
  accept slices of those records when it declares their complete layouts.
  A dependency must keep its layout private. Layouts used across modules,
  changes in generated layout names, records behind pointers, opaque records
  and slices of booleans require whole-program checking. With C imports,
  a module can poll an existing cancellation token with `task.check`.
  Spawning tasks still requires checking the whole call graph. The ordinary
  compiler handles unsupported interfaces, conflicting C symbols and linked
  projects with permission tables. Both paths retain the same input checks
  and link order.
- **Evidence.** `module.native.json` and `build.json` record each input with its library,
  version, license and SHA-256. For system inputs the digest covers the shared
  object on Linux, the SDK stub on macOS or the SDK import library on Windows.
  The `soname` field holds the ELF SONAME, dylib basename or lowercase DLL name.
  `crank sbom` lists every input as a component
  of its own, a system library with `soname` and without a digest.
  `crank report unsafe` lists them too.
- **Changes.** `c-inputs.toml`, also when it appears or disappears, and the files it names
  are inputs of every cache of checks and builds. `crank check --watch` and the language
  server follow them. A build with C inputs of a library is always linked again, so a new
  file of the system is seen. `crank check` reports E805, E802, E823 and E410. Only a
  build looks for system libraries and into objects.
- `crank add` takes such a library from a local folder once `allow-c` lists it. From Git
  or a registry it is refused, because those copy only `.crk` files.
- `crank-stream --allow-c NAME` (native only) lets that library of a guest use `extern`
  and `unsafe`. The guest's own `crank.toml` must accept it too. C and `unsafe` in the
  guest itself or in another library stay refused.

**What it cannot promise.** Version and license are what the author wrote. C can do
anything the process can, whatever the permissions say: also before `main`, in a
constructor or an IFUNC resolver, and to the memory of the program and of other
libraries. The rules above show what is linked, not what it does. They compare names
in the files, so code that replaces a function while the program runs is not seen, nor
is a library of the system that defines a name of another one or of the C library. Of two
section groups (COMDAT) with one name the linker keeps the first, as C++ needs it, and drops
the code of the other without a message. A system library loads its own
dependencies, and the loader of the system chooses the file at run time.

See `tests/test_c_inputs.py` and `tests/test_macos_c_inputs.py`.

## Experimental direct-Wasm stages 1–5

`--backend direct-wasm` and `build --target wasm --wasm-backend direct` opt into
binary emission without Clang. The default remains the full-language C/Clang
backend. `--release` only leaves out the trap reports: there is no optimizer to
turn on. The direct backend consumes the same checked, concrete structured IR.

Supported types include bool, void results, and all numeric scalar types, preserving
64-bit usize. Supported operations include literals, local bindings/assignment,
function calls and recursion, concrete generic specializations, if/while,
break/continue, short-circuit and/or, checked arithmetic/casts, scalar comparisons,
assert/assert_equal, and `float.sqrt`. Integer arithmetic never silently wraps; integer division
by zero, invalid shifts, and invalid casts trap under the ordinary language rules.
Float division is IEEE 754 and never traps.

Stage 2 adds fixed arrays, records, non-owning enums, exhaustive matching,
structural equality, mutable parameters, slice views/ranges, inferred-origin view
returns, and read-only/mutable for-loops. Aggregate values retain copy semantics
across bindings, argument evaluation and returns. Checks run before converting
64-bit indices to wasm32 addresses, so an out-of-range index cannot wrap into valid
storage. Equality compares fields and active enum payloads, never padding bytes.

Stage 3 supports non-owning error unions, including `E!void` and nested unions,
`fail`, `try` and lazy `catch`. Results use the `{ code, value }` layout of "Typed
errors" and a hidden output pointer. Propagation stores the code in the
enclosing function's result, even when its payload type differs, and restores the
function frame before returning. Catch handles language errors only; arithmetic,
bounds and stack-exhaustion traps remain traps. Equality examines only the active
success payload or the error code.

Immutable string literals are deduplicated UTF-8 byte sequences in active data
segments at or above address 65536. String values use a pointer/64-bit-byte-length
descriptor; equality and `.len` preserve embedded NULs and UTF-8 byte lengths.
Initial memory is sized at compilation to fit this static data; the reserved
stack bounds stay unchanged. There is no runtime string allocation.

Stage 4 supports numeric zero-initialized buffers and explicitly filled buffers of
the concrete copyable element types above, independent `clone` storage,
explicit moves, owning arrays/records/enums/error payloads, and `live_allocations`.
The private allocator uses 16-byte-aligned blocks above the static data, reuse of
released blocks by size, and checked `memory.grow`. It retains whole blocks without
splitting or coalescing them; memory is not returned to the host. Released blocks
wait in lists by capacity, one per multiple of 16 bytes below 256 and one per power
of two from there. A request takes the block released last if that has its exact
size, else one that fits among the first 8 in its own list, else one from the next
larger list that has any, else one from the rest of its own list. Memory grows only
when no released block fits. Clang Wasm uses the same lists. The 64 MiB limit
applies to each allocation request, not the whole heap. Size overflow, oversized
requests, and failed growth produce the ordinary allocation error. Empty buffers
own no allocation.

Shared destruction and lexical cleanup plans release active owner payloads and
run deferred calls in reverse order on scope exit, return, break, continue, and
`try` propagation. Return values are captured before cleanup; pending arguments
remain caller-owned until handoff. Runtime traps bypass cleanup. Stack reset on
reentry does not reclaim allocations abandoned by a trapped invocation; use a fresh
instance when complete reclamation after a trap is required.

Stage 5 lowers synchronous lexical contexts and the existing print and byte I/O
intrinsics. `io.read_all` builds a guest-owned byte buffer, handles chunked input and
EOF, and releases partial storage on language-level failures. A byte write uses
a success/error status rather than a partial-write count. Host callbacks borrow
memory only during a call and must not suspend or reenter the same instance. The
supplied JavaScript adapter rejects reentry and resets its invocation guard even
after a trap. Host exceptions and invalid callback results do not run guest cleanup.
See HOST-ABI.md for signatures, failure conventions and adapter obligations.

Every concrete function body and signature is checked, including unused functions
and dead branches. Only a function of a `core:` module that the program does not reach
is left out, in a check, a build and a run on every backend. Unsupported types,
operations and public signatures produce `W001`. A function that `main`, the exports
and the tests never reach is left out of the module, and so are the host imports that
only it uses; a program without any of these keeps every other function. Templates that
are never instantiated are frontend-checked but have no concrete backend body.
There is no silent fallback to Clang and no direct-backend release/optimization mode.

The module uses scalar Wasm values, function-local slots, structured branches, and
helper functions for checked numeric operations. Scalar-only programs need no linear
memory. Addressable programs use a stack page and a mutable stack-pointer global,
plus any pages needed for static strings. Modules using buffers or the allocation
counter include allocator helpers and growable memory; other modules retain fixed
memory. Host imports are selected from `env.write`, `env.integer`, `env.number`,
`env.read` and `env.write_bytes` according to the program. Error-returning main
uses `env.write(i32, i32)` for unhandled-error diagnostics.

The private calling convention passes aggregates by i32 addresses of caller-owned
snapshots; mutable parameters refer to the caller's storage. Aggregate results use
a hidden first i32 parameter pointing to caller-owned result storage, with no Wasm
result value. Scalar arguments/results keep their Wasm value representation.
A function declaring `using C` receives a final hidden i32 context pointer after
its ordinary parameters. Context frames use the same wasm32 storage layouts.
`with C = value` evaluates and snapshots the initializer once, then binds that
scoped storage. Calls select the nearest matching context; deferred calls preserve
the context bindings at their declaration. Context pointers cannot escape through
public exports or borrowed returns.
Storage follows the shared wasm32 layout plans; bool/i8/u8 occupy one byte, i16/u16
two and usize eight. On the stack and in locals a type below 32 bits is an i32
holding the sign- or zero-extended value. This is not a public aggregate interoperability contract.
Slice descriptors copy their data pointer and 64-bit length while sharing backing
storage. Rebinding a mutable slice parameter changes only its local descriptor;
element writes affect the borrowed storage. Until its last use the rebound slice keeps that
storage in place: changing it through another name is E172. Setting the slice again does not end its
use, so a loop that sets it in each step cannot also grow the storage. Lend the storage to one call
at a time there, `fill(mut own[0..])`, and set the slice after the last change. Array-to-slice assignment and return
borrow the original backing, subject to the existing origin/lifetime checks.

Function frames are statically sized, aligned to 16 bytes, and descend through the
reserved region `[1024, 65536)`. Entry checks available space before allocation;
exhaustion traps. Temporaries reuse their frame slots on successive loop iterations.
Every normal return restores the incoming stack pointer. Public entry wrappers reset
the stack before each invocation, allowing a new call after a trap. Internal calls
and recursion bypass those wrappers. Public signatures contain no guest pointers.
The error-main wrapper captures its output descriptor and releases its return slot
before invoking the host, so callbacks cannot invalidate its pending message.

Public scalar exports and test/main manifest entries match the Clang backend.
Raw foreign callers must supply valid
language-typed arguments, including the ranges of bool and of integers below 32 bits. Main accepts no arguments
and returns void, i32, E!void or E!i32. The generated uni_run wrapper returns an i32
exit status. An unhandled language error writes its exact message and a newline,
then returns 1; success returns 0 or the i32 payload.

Differential validation compares exact integer results and float bits, preserving
signed zero. NaN payload bits are unspecified; compare NaN classification. A trap is
compared as a trap outcome, not by runtime-specific diagnostic text. Current execution
uses Node, with additional host/capability checks through SpiderMonkey when GJS is
available. The [WASI stream filter](docs/guides/wasi-held-streams.md)
runs byte transforms under Wasmtime with explicit stream grants.
With `--preopen-files IN_DIR INPUT OUT_DIR OUTPUT`, the host opens a regular
input file and creates a new output file exclusively. Each name must be a
single filename in its granted directory. This mode inherits no standard
streams by default. With `--cancel-stdin`, the host subscribes to WASI stdin
readiness for cancellation through setup, reads, writes and flushes. Data
or EOF signals cancellation. The transform receives only file bytes. A failure can leave partial
output in the new file. The host checks the input type before opening it
and checks the held descriptor again. A concurrent replacement can still
block the open beyond the deadline.

## Native scalar C imports

`extern "C" fn name(args) -> result;` declares a native C import. Parameters
are scalars and slices (`[]T` or `mut []T`) of numbers; `base:c` below adds
pointers, records and callbacks. Results are scalars and void (the default),
never slices. The scalars and their C types, in both directions, are the integers
as `int8_t` to `uint64_t`, `usize` as `size_t`, `f32` as `float`, `f64` as
`double` and `bool` as `_Bool`. A slice of `bool` is E210: C could store another
value than 0 and 1 in it.
Each slice parameter expands to a pointer followed by `size_t` length:
`const uint8_t *` for `[]u8`, `uint8_t *` for `mut []u8`. The descriptor is
captured once in left-to-right operand order. No allocation, byte copy or
null terminator is added. An empty slice may have a null pointer; C must honor
its length and must not retain or use the pointer after returning. Mutable
arguments require writable backing and remain subject to ordinary loan checks.
The terminating semicolon is required. Owners, references, arrays by value, error
unions, variable arguments (`...`, E210), generics, other parameter modifiers and using capabilities
are excluded.

An import may have the name of a libc function, such as `strlen` or `qsort`.
Generated C calls it as `uni_import_NAME`, tied to the symbol by an asm label, so
the declarations of the libc headers that the runtime includes never meet it.
Nothing compares the two unless `--foreign-header` names the real header.

Every direct imported call requires a lexical `unsafe { ... }` scope in its own
function. Unsafe is an unconditional local scope with ordinary ownership, origin,
liveness, defer and cleanup checks. Guest wrappers may encapsulate unsafe calls;
calling a wrapper does not authorize foreign calls elsewhere. Unknown foreign
allocation/side effects propagate through wrappers and exclude allocation-free
and freestanding proofs.

Module visibility uses `export extern` and selective imports without creating a
guest export adapter. The original C symbol survives internal module renaming;
identical cross-module signatures coalesce and conflicting declarations fail.
Reserved C/generated identifiers are rejected. The unsafe author must supply a
matching C definition and honor its behavioral preconditions.

This feature requires native-only compilation and an explicit input: ordered
trusted native `.o` files or regular `.a` archives (`--foreign-object`),
preserving CLI link order, or system libraries. `--link-library NAME` (repeatable,
ordered, native only) links `libNAME.so`, or `libNAME.a` without one, as `-lNAME`
after all objects; `c` is libc. `module.native.json` records its name, path and
SHA-256 under `link_libraries`. The file is not copied: the loader reads the
system's own one. With a `[permissions]` table, `--foreign-object`,
`--foreign-bitcode` and `--link-library` need `extern` for `project` (E410), called
or not, because native code can run as it loads. A library may bring inputs of its own
("C inputs of a library"). Each object, including every
archive object member, must match the native target. Linux accepts ELF
relocatables. Windows accepts standard x64 or ARM64 COFF relocatables for
the host CPU. macOS accepts thin arm64 or x86_64 Mach-O relocatables with
a macOS build version. Thin archives, bitcode and malformed archives are
rejected as `--foreign-object` inputs. Unsupported engines reject declarations and
unsafe scopes before execution/emission. Objects are hashed and staged before
linking, with link evidence in `module.native.json`; their native code is trusted
for the whole process, including constructors and interposition. Same-runtime
reentry outside the callback contract, longjmp/foreign unwinding and background guest-runtime access
are unsupported. The public-entry active-call guard is a synchronous diagnostic,
not a sandbox or concurrency guarantee. See [the full contract and runnable
example](docs/reference/c-interop.md). Pointers and callbacks have a separate
`base:c` contract. [Native allocator providers](docs/reference/native-provider-runtime.md)
describe the supported allocator boundary.

### C exports

`export extern "C" fn name(params) -> result { ... }` defines the C symbol
`name`, exactly as spelled, in a native build, and an export of that name in a
Wasm module. Every module of the program may
define some; two with one symbol are **E210**. A reserved C word, `main`,
`memory`, `trap_report`, a C++ word, a name of the C library such as `write`, and
the prefixes `uni_`, `UNI_`, `u_function_` and `crank_` are refused (**E325**).

```text
export extern "C" fn checksum(data: []u8) -> u32 { ... }
// module.h: uint32_t checksum(const uint8_t *data, size_t data_len);
```

- Parameters: every integer type, `f32`, `f64`, `bool`, an `extern "C" type` by
  value, and `[]T` or `mut []T` of integers, floats or such records. Results: the
  same types without slices, `void`, or `E!T` of one of these with an error enum
  `E`. Anything else is **E325**: owners, `str`, pointers, `[]bool`, comptime
  parameters, `using` and `where`. In the entry module a leading `host: Host` is allowed and is not part of the C signature.
- A slice is a pointer and a `size_t` count named `NAME_len`; `usize` is
  `size_t` and `bool` is C `bool`. The memory is borrowed for the call. C must
  pass a valid, aligned pointer, and no overlapping `mut` slice.
- A null pointer with a count other than 0 traps (**R012**); with 0 it is an
  empty slice. A `--no-trap` build has no such check: there a non-null pointer is
  the caller's obligation, like its validity, and `module.h` says so.
- A `bool` by value must hold 0 or 1: any other value from C is undefined behavior,
  as it is in C, and is not checked.
- `E!T` returns an `int32_t` code and takes a last parameter `T *out`, which
  must not be null (**R012**) and is written only on success. Under `--no-trap` a
  null `out` is undefined behavior, which the comment in `module.h` says. `E!void` has no
  `out`. Code 0 is success; the others count the variants of `E` from 1, included
  ones in place, so inserting a variant renumbers those after it. `module.h` names
  them, and `LIBRARY_E_message` returns the NUL-terminated message of a code,
  never null. The data of a variant with fields does not cross; a comment in `module.h` names such variants. LIBRARY is `--library-name NAME` of the build, else the name of the
  root file without its extension, with `_` for a character that C does not allow.
  Two libraries in one program need different names. For `text.crk`:

```text
error ParseError { Empty, BadDigit = "not a decimal digit" }
export extern "C" fn parse(text: []u8) -> ParseError!u32 { ... }
// enum text_ParseError { text_ParseError_success = 0, text_ParseError_Empty = 1, text_ParseError_BadDigit = 2 };
// const char *text_ParseError_message(int32_t code);
// int32_t parse(const uint8_t *text, size_t text_len, uint32_t *out);
```

  Two error enums of one name, or a variant named `success` or `message`, are
  **E325** there.
- A trap ends the process, in every build. A hosted native library (no `main`, or
  `--native-artifact shared` or `static`) first reports it as
  `file:line:col: error[CODE]: message`, also with `--release`, on stderr or to the host:
  `void LIBRARY_on_trap(void (*hook)(const char *report));` in `module.h` sets a
  function that gets the line, without a newline, instead of stderr. With `--release`,
  `file` starts at the directory of the root file, or is `COLLECTION:path` for a file of
  a collection elsewhere. A long path loses its start (`...`), and a control character in
  it is an escape such as `\n`, in every build. Checks inside the runtime report
  `error: A check of the Crank runtime failed` instead, without a position. A null hook
  restores stderr.
  - Text still buffered in `stdout` may be lost, as with `abort()` in C: flush it in
    the hook if you need it.
  - The text is valid during the call. When the hook returns, the process ends by
    the trap signal. The hook must not call the library, nor leave by `longjmp` or
    a C++ exception; a trap inside it goes to stderr and ends the process.
  - Any thread may set the hook; the last one set counts. Threads that trap at the
    same time each call it at once, so it must be thread-safe, and the first that
    returns ends the process.
  - A `--no-trap` build has the function and never calls the hook. Stack overflow
    calls no hook: the host owns the stack and its guard.
- Every name in `module.h` must work in C to C23 and in C++: an export, a name of
  an error enum, a record or a field that is a keyword, a macro or type of the
  standard or POSIX headers, or that another of them has too, is **E325**. A record
  has the name that its module declares. Parameters are not part of the
  interface: `module.h` adds a `_` where it must.
- A call while this thread is inside a foreign call that Crank made traps (**R013**). Only
  an `extern "C" fn` with a body and no `export`, a callback, may be called there.
- Any number of threads may call the exports of a native build at once. Memory that
  one call can write must not be passed to another call that runs at the same time:
  that is the host's duty.
- `module.h` declares the exports and their records for C and C++, also beside
  the object of a freestanding build. `module.hpp` beside it is the same
  interface for C++23: `std::span` for a slice, `std::expected` with an
  `enum class` for an export that can fail (docs/guides/calling-crank.md).
  `--foreign-header` checks them against an existing header (**E213**).
- For Crank code it is an ordinary function on every backend: `crank test` runs
  the file, and calls need no `unsafe`.
- A Wasm host passes a slice as an address and an i32 count and a record as an
  address, with the same checks. [HOST-ABI.md](HOST-ABI.md), "C exports", has the
  signatures and how a host gets memory for them.

### Component exports

`crank build --target wasm --component` builds the same exports as a WebAssembly
component, `module.component.wasm`, and writes its interface as `module.wit`,
one world named after the library. This is a build mode, not syntax: the
source is unchanged, and for Crank code, the interpreter and a native build
nothing differs. The Wasm module then has the entry points of the canonical ABI
instead of the ones above.

- Numbers and `bool` keep their type, with `usize` as `u64`. `[]T` is `list<T>`,
  an `extern "C" type` with fields a `record`, an error enum an `enum`, and
  `E!T` a `result<T, E>`. Names are in kebab-case.
- The case of an error in the enum is its code minus 1; a result has no code 0.
- A list is borrowed for the call, as a slice is.
- `mut []T`, an opaque type, a pointer or array field, a name without a
  kebab-case form, two names with the same one, more than 16 flattened
  parameters and a list under `--profile freestanding` have no component form
  yet: **E217**, before any file is written.

A leading `Host` on an exported entry permits `time.now` and `time.sleep`
on the host monotonic clock in hosted components. The generated world
declares the WASI 0.2.3 monotonic clock interface when needed and also
declares the poll interface for sleep. Timer resources stay inside the
adapter. Other host imports, including the wall clock, remain unsupported.

[HOST-ABI.md](HOST-ABI.md), "Component exports", has the core signatures.

### base:c types, pointers and callbacks

`import "base:c"` binds `c` (docs/design/interop-design.md section 1). Native only,
like every C form; the types keep the bare spellings already in the tree. A
pointer operation below is **E212** on every other target, with or without an
`extern` declaration in the program.

- `extern "C" type Name { field: T, ... }` is a record with C layout: fields in
  declaration order, C padding, never reordered. Fields are C scalars,
  fixed arrays, other C-layout records, pointers and `CFn`.
  `module.h` and `module.imports.h` declare the `struct` with the declared
  names, for C and C++, and one file may include those of several modules when a
  shared name has one definition. Each header has the records that its functions
  need; two different ones of one name there are **E325**; `module.c` asserts its size, alignment and every
  offset. `--foreign-header H` (repeatable, native only) compiles a probe that
  includes `H` in place of the generated structs, with the generated
  prototypes and an assert for each layout and field type; a differing
  prototype, field type or layout, or a missing struct or field, is **E213**
  naming it. A record that the header declares only as
  `typedef struct { ... } Name;`, with no tag, is compared under that typedef name.
  A `bool` in such a record is one byte. Crank writes 0 or 1 and reads any other
  byte that C left there as `true`, on the native target and both Wasm backends; so
  it reads a `bool` behind a C pointer. Copying or returning the record keeps the
  byte. A `bool` passed by value follows the C ABI, where the caller makes it 0 or 1.
  `extern "C" type Name;` is an opaque handle:
  it has no size and appears only behind a pointer. Invalid layout is **E213**.
- `Ptr(T)`/`MutPtr(T)` are non-null; `NullablePtr(T)`/`NullableMutPtr(T)`
  may be null. All four are one C pointer. Non-null converts to nullable and
  writable to read-only at a call; nothing converts back. A nullable pointer
  where a non-null one is required is **E218**; `try c.non_null(p)` is the one
  conversion, a compare and a branch at that line. `c.null(T)` is the null
  constant.
- `c.Opaque` (also `Opaque`) and `c.Char` exist only behind a pointer: `void *`
  and `char *`. C's `char` is neither `int8_t` nor `uint8_t`, so
  `Ptr(u8)` for a `char *` fails `--foreign-header` (E213). Neither has a size, so
  `c.read` of one is E370; `c.cast(p, u8)` reads the bytes. Text from C has no
  length here: call `strlen`, then `c.slice_from(c.cast(p, u8), n)`.
- `c.LongLong` and `c.UnsignedLongLong` are `long long` and `unsigned long long` as
  a parameter or result of an import, and nowhere else. The value is an `i64` or
  `u64`; only the C prototype differs, since `int64_t` is `long` on 64-bit Linux.
- `CFn(fn(A..) -> R)` is a C function pointer. `extern "C" fn name(..) -> R {
  body }` defines a callback with that C symbol: no `using`, generics,
  comptime, `mut`/`ref` parameters or `E!T` result (**E215**). The symbol
  traps unless the calling thread is inside a foreign call: each foreign
  call raises a per-thread depth, and the callback saves it, clears it for
  its body and restores it. A call from another thread, or after the
  runtime returned to its host, traps; a retained callback called during a
  later foreign call on the same thread runs. `c.function_of(name)`
  names a callback; a mismatched `CFn` signature is E215.
- Pointer and `CFn` values bind to locals: `c.null`, `c.function_of`,
  `c.non_null` and pointer-returning foreign calls may be named before the
  foreign call that uses them. In a program with `extern "C"` functions they
  keep their C pointer type; `base:ptr` storage in such a program is not
  lowered yet.
- Inside `unsafe` (**E375** outside): `c.pointer_of(s)` / `c.pointer_of(mut s)`
  gives `Ptr(T)` / `MutPtr(T)` to the first element of an array or slice (the
  place itself, not a copy); `c.cast(p, U)` retypes keeping mutability;
  `c.read(p)` loads, `c.write(p, v)` stores through a `MutPtr`, and
  `c.offset(p, n: i64)` moves by `n` elements, unchecked. Reading or writing
  through a nullable pointer is E218.
- `c.read` and `c.write` copy the bytes of one `T`. No rule ties memory to a
  type for them: after a write through `MutPtr(i32)`, a read through a `c.cast`
  of it to `MutPtr(f32)` gives those bytes as an `f32`, and the reverse.
- Inside `unsafe`: `c.slice_from(p, n: u64)` is a `[]T` view of `n`
  elements at `p`, and `c.mut_slice_from(p, n)` a writable one over a
  `MutPtr`, passed as `mut c.mut_slice_from(p, n)`. No copy is made;
  indexing keeps its bounds check against `n`. The view borrows from the
  enclosing `unsafe` block: returning or storing it is **E371**.
- While such a view of `T` lives, do not change its memory through a slice of
  another type: indexing is a typed access, and the C compiler may keep the old
  element. This is the author's duty, like the validity of `p`; `c.read` and
  `c.write` beside the view are fine, and no program without `unsafe` can reach it.
- An exported function whose signature mentions a pointer or `CFn`, or an
  exported non-C record with such a field, is **E214**: the safe surface is
  slices, owners and `extern "C" type` values. This holds in every module of the
  program. A `private` field of a type that implements `cleanup.Cleanup` may hold a
  pointer: no other module can read the field or make such a value, and the value
  cannot be copied, so its `cleanup` releases the pointer once.
- An `unsafe` block containing no operation that needs it is warning
  **W370**.
- **W378** advises on `ptr.offset` and `c.offset` unless the count is
  literal zero or a literal within a known fixed extent. The checker
  follows direct fixed storage addresses, immutable pointer copies, literal
  offsets and `c.cast` in bytes. It also warns on a scalar read, write or
  literal-length raw view extending past a known allocation. It can warn
  on valid guarded offsets and on legal one-past pointers.
- **W379** advises when a call takes simultaneous slice arguments including
  a raw-derived view and a writable loan. It recognizes direct raw views
  and immutable local copies. It skips literal zero-length raw views and
  ranges shown separate by storage identity or byte offsets.
  Neither warning establishes allocation validity or disjointness.
- On source files, `check`, `build`, `run` and `test` accept `--strict-unsafe`
  to reject these sites as **E378** and **E379**. Ordinary errors stay
  mandatory in either mode and unused blocks remain warnings.
- `c.size_of(T)` and `c.align_of(T)` fold to `usize` constants of the C
  layout; an opaque handle has none (E213).
- `c.errno()` (in `unsafe`) reads the thread's `errno` as `i32`. It must be
  in the statement right after the foreign call it reports on, or the first
  statement of that statement's branch (**E219**), so no other call can
  overwrite it first.
- Foreign parameters also take `[]T` / `mut []T` of an `extern "C" type`, as a
  pointer and `size_t` count; C-layout records cross by value as parameters and
  results.
- Casting between a pointer and a function or `CFn` is **E377**.
- `core:` modules declare no `extern "C"` item (**E374**).

The author of unsafe code must uphold these [pointer lifetime
rules](docs/reference/c-interop.md#pointer-and-callback-lifetimes).

- A copy, offset or cast preserves the original allocation and cannot
  extend the accessible range or confer write access. Every intermediate
  offset must stay in range or one past the end without wrapping. A pointer
  one past the end can step back but cannot be dereferenced.
- Raw pointers may alias. Access must respect active checked loans, even
  during callbacks. Access an exclusive loan only through that loan or a
  pointer derived from it. The typed-view rule above still applies.
- The whole object must fit in the authorized range. Meet the target's
  alignment requirements for conversions, typed views and accesses. Read
  only initialized values. Struct padding is not initialized data.
- Keep the backing storage alive and stationary through the last access.
  Relocation, release or reset invalidates existing pointers. Reusing the
  address does not revive them. A slice argument to C expires on return.
  Retaining a callback does not retain its data. A separately retained raw
  pointer needs an explicit lifetime agreement with C. Revoke access before
  cleanup on both ordinary and error exits. A trap promises no cleanup.
- Foreign code and native providers must respect the original storage
  permissions and release protocol. A raw alias grants no right to access
  runtime metadata or free guest storage.

### Declarations from a C header: `crank bindgen`

`./crank bindgen HEADER [--match PATTERN] [-o FILE.crk]` reads a C header with
`clang -Xclang -ast-dump=json -fsyntax-only` and prints the declarations above
for what the header itself declares: `extern "C" fn` for functions,
`extern "C" type` with fields for structs (one that has only a typedef name,
`typedef struct { ... } Name;`, takes that name), an opaque handle for a struct
with no definition, `type name = T` for typedefs, a capitalised alias
(`type DemoPoint = demo_point`) for a record whose tag starts in lower case, so
that a record literal can name it, and `const` for enum
constants and for the header's own macros that are one integer. Every C pointer
becomes `NullablePtr` or `NullableMutPtr`. It is a tool run by hand: no build
runs it, and its output is ordinary source that is committed.

- What has no Crank form is left out and named, in a `// skipped NAME: reason`
  line and on stderr: unions, bit fields, variable
  arguments, `static` and `inline` functions, macros that are a floating-point
  number (a constant is never a float, E705), `long double`, `char` by
  value, arrays with no length, and each function that needs one of them.
  Bindgen checks the target ABI with Clang. It accepts x86-64 and AArch64
  Linux (LP64) and Windows MSVC (LLP64). Windows `long` and `unsigned long`
  are distinct from the fixed-width 32-bit C types and are skipped.
  A Windows enum without an explicit underlying type must fit signed
  `int` and maps to `i32`. Use a fixed underlying type for wider values.
- The output starts with a provenance comment: the header's path, relative to
  the folder of the generated file, and SHA-256,
  the same for each project header it includes, the Clang version, the target,
  the flags and the pattern.
- `./crank bindgen --check FILE.crk` regenerates from what that comment records
  and compares the text; a difference is **E324** and exit status 1. A header
  path given too replaces the recorded one.

## Function values (slice 1: non-capturing)

`fn(P1, ..., Pn) -> R` is the type of a non-capturing function value; `-> R`
is omitted for `void`. Naming a top-level function where no local binding of
that name is in scope produces its value. A local of function type is called
with ordinary call syntax, `f(x)`; a function value stored in a record field
is read into a local first (`let g = r.apply; g(x)`), since calls are
qualified and `value.method()` is not a call through a field.

- Parameters and results may be numbers, `bool` or plain records. A result may
  also be `void`. A plain record here is a nonempty, copyable, non-generic
  Crank `type` whose fields are all public numbers or `bool`. Field alignment
  is allowed. Nested records, tokens, distinct types, C-layout records and
  types with `Cleanup` are excluded (E711).
- A call selects the function before evaluating arguments. Each argument
  is copied by value from left to right, so a later argument may change the
  original binding without changing the copy already passed. A record result
  is an independent value.
- Only functions without `comptime`, `mut` or read-only `ref` parameters,
  without a capability and without `extern` linkage are values (E710).
- Function values are copyable, own nothing, and cannot be printed.
- Calls use the callee's ordinary calling convention. The interpreter keeps
  the callee name. C uses a function pointer with records passed by value.
  Direct Wasm stores the callee's slot in one funcref table and calls it with
  `call_indirect`. The caller provides a slot for each record argument and a
  leading result address for a returned record. A signature using records
  may have at most 1000 parameters counting that result address (E711).
  The table and element section exist only in modules that take a function
  value.

A function value captures nothing. Literals that capture are the two forms below:
a borrowed `ref fn` parameter and an owning `own fn` value. The decisions are in
[docs/design/closures-design.md](docs/design/closures-design.md).

## Closures (slice 1: non-escaping literals)

`fn [mode name, ...](p: P, ...) -> R { body }` is a closure literal. Its
capture list may be left out when it is empty; a capture is `copy x` (the
value at creation), `ref x` (a read-only borrow of the enclosing place) or
`mut x` (an exclusive borrow, passed as an explicit `mut` argument). `copy`
and `ref` captures are read-only inside the body. `ref fn(P...) -> R` is a parameter
type: a borrowed callable that the callee may call or pass on to another
`ref fn` parameter, never store or return.

- A literal is allowed only as an argument to a `ref fn` parameter of a
  named function (E233); a named top-level function is also accepted there.
- What a literal leaves out, it takes from the function type of the parameter
  it is passed to: `fn (a, b) { return a.x < b.x }` passed to a
  `ref fn(ref Point, ref Point) -> bool` is
  `fn [](a: ref Point, b: ref Point) -> bool { return a.x < b.x }`, and both
  compile to the same code. All parameters have a type or none has (E002). The
  result type can be left out in either case. `return` stays required.
- Captures are checked as extra arguments of that call, so the argument
  overlap rule (E112) covers them.
- Each literal specialises the callee: its body becomes a function whose
  leading parameters are the captures, the callee is cloned with the
  `ref fn` parameter replaced by those captures, and `f(x)` in the clone is
  a direct call. The environment is the call's own arguments: no allocation
  and no indirect call. A `ref` capture of a number or `bool` is passed by
  value, since the borrow already forbids writes during the call. The number of such
  copies has no limit; a chain of them without end is E183 ("Copies without end").
- A `ref fn` type may take and return any value type, including nested
  records, slices and `E!T`, since every call is direct.
- `try` in the body returns from the closure.
- A call may omit the comptime types of such a function as of any other: they
  come from its plain arguments, expected result and callback signatures.
  Once a literal's inputs are known, typed returns in its body can determine
  missing result arguments. Bare numbers and open constructors need context.
  For example, `option.map(at, fn (i) { return i + 1 })` maps an
  `option.Option(usize)` to another even without a result annotation.
  The lifted body must still check against the resulting signature on every
  path. A cycle with no known input stays E360.
- A `ref fn` parameter passed on to another `ref fn` parameter becomes, in
  each specialisation, a literal with the same captures that calls the
  original target, so the next callee is specialised in turn.
- E229: the body uses an enclosing local it did not capture; the hint shows
  the literal's head with the name listed. E232: `move`
  capture (escaping slice), or `copy` of an owner. E234: parameters or
  result differ from the `ref fn` type. E235: duplicate capture, capture of a
  non-local, or a parameter shadowing a capture.

## Escaping closures (`own fn`)

`own fn(P1, ..., Pn) -> R` is an owning, escaping callable. It is created
only by `closure_in(space, literal)`, which charges the environment to the
named `Arena` and is fallible, so the creating line carries `try`:

```
fn make_adder(space: mut Arena, k: i32) -> mem.Error!own fn(i32) -> i32 {
    return try closure_in(mut space, fn [copy k](x: i32) -> i32 { return x + k })
}
```

- A closure literal is `fn [captures](params) -> R { body }`; every
  enclosing local the body reads is listed (E229).
- It may leave out its types where the `own fn` type is written: a `let` with
  a type, the result of the enclosing function, the parameter of a function
  without comptime parameters, a field of a record or payload that is not
  generic, or an array element. Elsewhere the parameter types are needed (E234)
  and a missing result type is void.
- Escaping captures are `copy x` (a copy of a non-owner) or `move x` (the
  environment takes the owner and the source binding is consumed). `ref` and
  `mut` captures cannot escape, and `copy` of an owner, `move` of a
  non-owner or a capture of an unhandled `E!T` is E232. Duplicate captures, captures of non-locals and
  parameters shadowing a capture are E235.
- A literal anywhere other than the last argument of `closure_in` or a
  `ref fn` argument is E233 (one code for every stray literal); `closure_in`
  with a first argument that is not an `Arena` is E231.
- An `own fn` local or parameter is called with ordinary call syntax
  `f(x)`; a `ref own fn` parameter borrows one. Values move like any owner,
  can be returned and stored in record fields; a field is read into a local
  before it is called.
- A capture, parameter or result may be an instance of generic data, as in
  `copy box` of a `Box(i32)` or `move boxes` of a `Buffer(Box(i32))`. Inside
  a generic function the literal may not depend on a compile-time parameter,
  in a type or by name (E233): one environment serves every copy.
- Inside the body, `copy` captures are immutable values and `move` captures
  are read through a borrow of the environment. The body is checked as its
  own function: `try` returns from the closure, and it may create and call
  further escaping closures.
- An `own fn` is an owner: a plain use that would copy it is E160 (write
  `move f`, `ref f`, or pass it to a `ref` parameter), and it can be
  captured only with `move`.
- Cleanup: the environment drops its `move` captures exactly once, in reverse
  capture order, when the last owner of the value goes out of scope.

Lowering is done on the checked source tree, so every backend sees ordinary
records, enums, arena buffers, `match` and direct calls and no backend has
closure-specific code. The value is a code word and an environment handle:
each `own fn` signature becomes an enum whose tag selects the closure
literal and whose payload is a one-element `Buffer` of the literal's
environment record, reserved from the `closure_in` arena, so the value's
size does not depend on any environment. Each body is a function taking the
captures before its parameters; each creation reserves and fills the
environment and builds the variant; each call dispatches on the code word
and calls the body directly. A whole-program flow pass finds the literals
that can reach each call site (through bindings, moves, returns, `own fn`
parameters and record fields); a site reached by at most four calls a dispatcher that
handles only those directly, so one literal costs a tag compare and an
inlinable call. A signature that is called but never created has no values: its
calls check like any other and are unreachable. The checker runs a probe pass
and a check of the rewritten program only when the program uses `closure_in`
or `own fn`; other programs are checked once and compile unchanged.

- `closure_in` may stand wherever a value may: a record field, also of a nested
  record, a variant's payload, an array element, a record pushed into a buffer,
  or an argument. A function type is not a generic argument, a field of generic
  data or the element type of `buffer.reserve` (E130); a record with an `own fn`
  field is.
- Origin: a closure depends on the arena of its `closure_in`. Arena provenance
  follows it like any storage in an arena: through calls, records, payloads,
  arrays, buffers, `try` and `catch`, patterns, `mut` parameters and the
  captures of another closure. The arena is destroyed after the last use of
  every closure that depends on it, not at its own last use.
- E230: an `arena_reset` while a closure in the arena is still used on some path
  after it; returning a closure in an arena of the function, also inside another
  value; and storing one in a place that outlives the arena. The diagnostic is at
  the reset, the return or the store, and after a reset its help names the line
  of the later use. A reset with no later use is valid, so an arena can be filled
  again, also in a loop.
- A closure that owns a capture or has a non-scalar parameter or result has an
  environment to destroy, so its own cleanup counts as a use: resetting the arena
  on a path that leaves the function before the closure is called is E230 for it.
- What a place held stays counted: after `h.f = g`, `h` depends on the arenas of
  both the old and the new closure.

## Concrete generic data

Records and enums can declare explicit type parameters: `type Box(comptime T: Type) { value: T }` and `enum Choice(comptime T: Type) { Empty, Value(T) }`. Construct them with `Box(i32) {value: 7}` and `Choice(i32).Value(7)`; match arms name the enum, and may leave its type arguments out because the matched value fixes them: `Choice.Value(v)` is `Choice(i32).Value(v)` when a `Choice(i32)` is matched, also in nested patterns, in `match borrow` and inside generic functions. An arm naming another generic enum is E190. Templates elaborate to distinct concrete nominal types before ordinary ownership, origin and layout checks. Type names resolve in their lexical module, not a caller’s merged namespace.

A generic record or enum may put trait bounds after its parameter list, as in
`type Key(comptime T: Type) where T: sort.Ordered { value: T }` after
`import "core:sort"`. Separate parameter bounds with commas and combine
traits with `+`. Each bound names a declared type parameter and a trait
visible in the declaring module (E220). Every concrete application must
satisfy all its bounds (E223), including nested applications and those first
formed during function specialization. A concrete application in a field
of a generic data declaration is checked even when that declaration is
unused. A use that depends on a type parameter can defer the check
until specialization. A function's own bounds determine the methods it may
use on its type parameters.

Arguments admit numeric types, bool, str, ordinary records/enums, nested concrete applications and supported Buffer types. A read-only view `[]T` is an argument too, of generic data and of generic functions, as in `Option([]u8)` and `unwrap_or([]u8, found, "none")`: each concrete copy is checked like ordinary code, so one that would store the view in an array, a buffer or a `mut` local is rejected (E120, E122, E170), and a nested `[][]T` is E120. Arrays and error unions may appear in fields, but raw arrays, errors, void, Type and contexts are not generic arguments in this slice. Defaults and integer data parameters are deferred.

A generic record may declare a shared reference field, as in
`type Pick(comptime T: Type) { item: ref T }`. The declaration must satisfy
the reference field rules even if unused. The compiler checks requirements
that depend on a type parameter after substitution. For example, `Pick(i32)`
is valid and `Pick([]u8)` fails because the field would refer to a view
(E172). A record may contain `pick: Pick(T)` by value. Neither a reference
nor a record containing one can serve as a type argument (E172).

A constructor may leave its type arguments out where its place already has a
type: `return Option.Some(x)` in a function returning `Option(T)` or
`E!Option(T)` is `return Option(T).Some(x)`, and `Box { value: 7 }` in a
`Box(u8)` field is `Box(u8) { value: 7 }`. Such places are a returned value, an
annotated `let`, the right side of an assignment, a field, an array element, a
variant's payload, an argument, a pushed or replaced buffer element, the fallback
of `catch`, and the right side of `==`, `!=` and `assert_equal`. Only the expected
type decides; the payload is then checked against it and never consulted. In a
call that omits its comptime arguments, such a constructor binds none of them,
like a literal (E360 if nothing else does). Anywhere else, as in
`let x = Option.None`, it is E130, and a place of another type is E103. Both
spellings compile to the same code.

Generic functions may use their Type parameters in data applications in signatures,
constructors and match arms. Specializations share the concrete data-instance interner
with the base program. Existing move rules apply after substitution: `move` on
copyable T copies without consuming its source, and an owning T requires explicit transfer. See the
[generic function contract](docs/reference/generic-functions.md).

A compilation admits any number of distinct instances ("Copies without end"), at most 64 concrete storage levels for a layout involving generic data, and 4096 characters per generic display name. Exceeding these bounds produces E183. Declaration cycles, including expanding dependencies in unused templates, are rejected. The [generic data contract](docs/reference/generic-data-contract.md) specifies identity, admission and storage behavior.

## Slabs and ids

`Slab(T)` is an owning, append-only sequence of copyable `T`; `Id(T)` is a
copyable 32-bit index into a slab. Both are compiler-known types. A slab has
the `Buffer(T)` layout and an id the `u32` layout on every backend.

- `slab_reserve(T, mut allocator, capacity) -> mem.Error!Slab(T)` allocates;
  `slab_push(mut slab, value) -> mem.SlabError!Id(T)` appends and fails with `SlabFull` (`slab full`)
  at capacity, leaving the length and every existing id unchanged.
- `slab_push` is a write to the slab, as `buffer.push` is to a buffer: no reference to the slab or an
  element may be used after it (E172, E715).
- `slab[id]` is a place (read, write, field access); `slab.len` is a
  `usize`; `slab_clear(mut slab)` sets the length to zero. It is a write to every element:
  no reference to one may be used after it (E172, E715).
- Only `slab_push` creates an id. An id has no literal, no cast and no
  arithmetic; `==` and `!=` compare ids, and `id_index(id) -> usize` reads
  the index for printing and hashing. `print` rejects an id and any value
  that contains one (E249, E193).
- A slab is indexed only by an `Id` of its element type, and an id indexes
  only a slab (E240). A type may mention itself through `Id`: the id is
  fixed-size, so E121 does not apply.
- A slab is not a buffer: buffer mutation intrinsics and `buffer.capacity`
  reject it (E247). It has no ranges and no `clone` (E243): a view or a
  copy would let ids reach elements outside the slab that minted them.

**Niche enum layout.** An enum with exactly two variants, one without a
payload and one whose payload is an `Id(T)`, in either order (for example
`enum Child { None, Some(Id(Node)) }`), is one `u32` word with no tag on the
native, Clang Wasm and Direct Wasm backends: size and alignment 4. The word
`4294967295` (2^32 - 1) is the payload-less variant and any other word is the
id of the payload variant. Construction stores the word, `match` is one
compare against the reserved word, and `==` compares the two words. Every
other enum keeps the tag-and-payload layout. The interpreter keeps its tagged
value; the layout is not observable, since an id has no cast and no literal.

- Claim: no id equals the reserved word.
  1. Only `slab_push` creates an id, and its index is the length before the
     push, which is below the slab's capacity.
  2. `slab_reserve` is the only source of a capacity and fails with
     "allocation failed" when `capacity * size(T)` exceeds the 64 MiB
     allocation limit (`UNI_ALLOCATION_LIMIT`, `wasm_allocator.CAP`, the
     interpreter's limit). Every element type occupies at least one byte.
  3. So an id is below 2^26, far from 2^32 - 1. Raising the allocation limit
     to 4 GiB or adding a second source of ids would need a capacity check.
- The all-zero word is the payload variant holding id 0, not an empty value.
  A niche enum owns nothing, so no backend clears or destroys one.

Diagnostics use the handles range E240 to E249 of the diagnostic registry
(docs/design/design-order.md section 3, branch `docs/design-order`): E240 wrong
index or slab type, id of another slab, or ambiguous brand; E241 stored
value links outside its own slab; E242 id used after its slab was cleared,
moved or destroyed; E243 ids or slab storage leaving the slab; E244 free; E245
reserved for view-carrying records. Slice 2a assigned the rest of the range: E246 non-copyable slab
element, E247 slab or buffer operand mismatch, E248 `id_index` operand,
E249 id used as a number.

**Bounds check.** Every `slab[id]` must be proven by the brand rules H1 to
H7 of docs/design/handles-design.md (branch `docs/design-handles`); a program with
an unproven one is rejected. The compiled backends then omit the bounds
check and the interpreter keeps it; "Proven check elision" gives the
soundness argument and the invalidation rules. An id that outlives
`slab_clear` or indexes another slab is a compile error (E242, E240), not
a trap.

## Owned byte builder

`ByteBuilder` is an opaque move-only owning type, with ordinary aggregate/error-result
cleanup but no direct fields, indexing, views, equality or printing. It is excluded
from generic Type arguments and Buffer element admission in this slice. The
[ByteBuilder contract](docs/reference/byte-builder.md) specifies its library and intrinsic operations.
Reserve and append use checked additional length, geometric allocation with one
distinct exact fallback, and unchanged initialized contents on allocation failure.
Exclusive destination/source overlap is rejected even for empty append. Clear
retains capacity. Consuming finish is non-fallible: transfer nonempty backing into
prefix-limited Buffer(u8), or release reserved-empty backing and return canonical
empty storage. Existing Buffer layouts and scalar export ABI remain unchanged.

## Optional values

`core:option` exports `enum Option(comptime T: Type) { None, Some(T) }`, the one
optional value shared by libraries. `is_some(T, ref value)` tests it without
consuming it. `unwrap_or(T, value, fallback)` returns the payload or `fallback`
and drops the other once. `T` follows the generic data rules: a read-only view is
a payload, as in `Option([]u8)`, and a reference is not. `core.map.get` reports absence as `key not found`; `catch` or a
`match` on the result handles it.

## UTF-8 library boundary

`core.utf8.validate(bytes: []u8) -> utf8.Error!void` validates a read-only byte slice without
allocation, I/O or mutation. It fails with `InvalidUtf8` (`invalid UTF-8`) for malformed encoding,
including truncation, overlong forms, surrogate encodings and values above U+10FFFF.
Empty input, ASCII NUL, BOM bytes and Unicode noncharacters are valid. Validation
performs no normalization or BOM removal and reports no byte offset. It does not
introduce a Text type or guarantee validity after later mutation of the backing.

One character of any `[]u8` has three functions in the same module:

- `decode(data, at) -> utf8.Error!utf8.Scalar` reads the character that starts at
  `data[at]`: `value: u32`, its scalar value, and `size: usize`, its 1 to 4 bytes.
  It fails with `InvalidUtf8` for the same bytes as `validate`, and inside a character.
- `next(data, at) -> usize` is the position after that character. Broken bytes count
  together as far as they could have begun a character, and are one byte
  otherwise, which is how the Unicode Standard and Python replace them by U+FFFD.
  A loop that takes `next` after a failed `decode` therefore replaces as they do.
- `append(mut out: Buffer(u8), value: u32) -> mem.Error!void` adds the UTF-8 of a scalar
  value. A surrogate or a value above U+10FFFF becomes U+FFFD, so valid text stays
  valid; `scalar` in `core:format` fails for them. When growth fails, `out` is unchanged.

`decode` and `next` trap (R004) unless `at < data.len`.

For chunked input, `utf8_stream.new()` in `core:utf8_stream` creates a
`Validator`. Each `feed(mut state, chunk)` continues the previous chunk
without allocating or retaining the input. `valid_bytes(state)` returns
the `u64` byte length of the complete valid prefix. It excludes any pending
or malformed sequence. Malformed input causes `InvalidUtf8` on this and
all subsequent calls to `feed` or `finish`. If the total byte count including
pending bytes would exceed the `u64` limit, `feed` fails with `StreamTooLong`
before consuming the chunk. The read-only `finish(state)` returns the
`u64` count of Unicode scalars or `InvalidUtf8` for malformed or incomplete
input. An incomplete sequence can still be completed by a later chunk.
See the [library and echo protocol](docs/reference/utf8.md).

## Format writer library

`core.format` writes values as bytes into caller scratch without allocation
(slice F2 of [text formatting](docs/design/text-format-design.md)). `Writer` is a
stored-view record `{out: mut []u8, used: usize}` built from a scratch
parameter, so it cannot outlive or be returned past that scratch. Writes are
`byte`, `bytes`, `repeat`, `text` (`str`), `owned_text` (`Text`),
`scalar` (UTF-8 of one Unicode scalar value), `boolean`, `decimal_u64`,
`decimal_i64`, `hex_lower_u64`, `hex_upper_u64`, `octal_u64` and
`binary_u64` (bits, no sign or prefix), `padded_text`, `padded_u64`,
`padded_i64` and `zero_padded_i64`. Every write is `format.Error!void`; one that does
not fit fails with `NoRoom` (`output buffer full`) and leaves `used` and the accepted bytes
unchanged, and the writer keeps no error state. `scalar` fails with
`InvalidScalar` (`format: invalid scalar value`) for surrogates and values above U+10FFFF.
`Padding {width, align, fill}` counts width in Unicode scalar values (bytes that
are not `10xxxxxx`), aligns `Left`, `Right` or `Center` (extra fill on the
right), writes wider values whole, and fails with `FillNotAscii`
(`format: fill is not ASCII`) for a fill byte of 128 or above. `drain_to_byte_builder` appends the accepted bytes
to a `ByteBuilder` and empties the scratch; growth fails with `mem.Error`
and leaves the scratch unchanged. `append_u64(mut out, value)` needs no `Writer`:
it appends the decimal digits to a `Buffer(u8)`, which grows in its own
allocator; growth fails with `mem.Error` and leaves the buffer unchanged.
`append(mut out, value)` does the same with the `Describe` of any value, of any
length: `format.append(mut line, count)` for a `usize`, or a record described
`from fields`. It fails with `format.AppendError`, which is `format.Error` and
`mem.Error` together, and then `out` holds what it held. It gives `describe` 32 bytes
at first and calls it again with up to twice the room as long as it fails with `NoRoom`;
`out` grows only when all its spare capacity was too little. A handwritten `describe`
must therefore pass that error on and do nothing but write. When it fails with a
`NoRoom` of its own, from a scratch that is too small, `append` ends with `OutOfMemory`
once `out` can grow no more, and `out` keeps that capacity.
A `str` is described in quotes; its bare bytes are `buffer.append(mut out, text)`.
A program that does not import the module emits no code from it.

`write(mut out, "line {}: {}\n", a, b)` makes such a chain of writes with one call. `out` is
a `Writer` or a `Buffer(u8)`; another target is E103.

- The format is a string literal (E340), read when compiling. `{}` stands for the next
  argument, `{{` and `}}` write one brace, and nothing else may stand in braces (E342).
  There is one argument for each `{}` (E341). Columns are written with the `padded_*` calls.
- `{}` writes an integer of any type in decimal (a `u8` too, so `'a'` is `97`), `f32` and
  `f64` in their shortest form as `print` does, a `bool`, the bytes of a `str`, `[]u8`,
  `[N]u8`, `Buffer(u8)` or `text.Text` as they are, and any other type by its
  `format.Describe`. A type without one is E343. In a generic function a `T: format.Describe`
  is always written by `describe`, so there a `str` has quotes.
- It is a call: the arguments are evaluated once, from left to right, before anything is
  written, and are borrowed as those of any call. A view of the target is refused (E112, E172).
- It fails with what the writes fail with: `format.Error` for a `Writer`, `mem.Error` for a
  `Buffer(u8)`, and `format.AppendError` for a `Buffer(u8)` when an argument uses `Describe`.
  After a failure the target holds the pieces before the one that failed, where each text
  between placeholders and each argument is a piece. Of the failed piece it holds nothing,
  except that a `describe` that fails halfway leaves in a `Writer` what it had written.
- It allocates nothing but the growth of the `Buffer(u8)`, in the allocator of that buffer.
  `try format.write(...)` compiles to the calls a person would write.

`format.write` is no function value (E710). See [format.write](docs/reference/format-write.md).

## Text parsing library

`core:parse` turns text into a value without allocation:
`parse.value(T, text: []u8) -> parse.Error!T` for every integer
type, `f32`, `f64` and `bool`. Another type is E223, unless the program
implements the trait `Parse { fn from_text(text: []u8) -> Error!Self }` for it.

- The whole text is the value. White space, `_`, and the prefixes `0x` and `0b`
  are bad characters; numbers are decimal.
- `Error` is `EmptyInput` (no bytes), `BadCharacter` (not a value of that kind, which
  includes a text that stops early, such as `-` or `1e`) or `NumberOutOfRange` (a
  well-formed number the type cannot hold). `BadCharacter` wins: `999x` as a
  `u8` is not `NumberOutOfRange`.
- Integers are an optional `+` or `-` and digits. Leading zeros are allowed. A
  sign is accepted for unsigned types too, where `-0` is 0 and `-1` is
  `NumberOutOfRange`.
- `bool` is exactly `true` or `false`.
- Floats are an optional sign, digits, optionally `.` and digits, optionally
  `e` or `E`, a sign and digits; `inf` with an optional sign; or `nan`. The
  result is the nearest value of the type, ties to even, for a text of any
  length, with the same bits on every backend (a NaN's are unspecified). `f32`
  is rounded once, not through `f64`. A finite text that rounds past the largest
  finite value is `NumberOutOfRange`; one that rounds to zero is zero with its sign.

What `print` writes for a supported value parses back to that value. Importing
the module costs the code of the parsed types only: programs that parse no
float carry no float tables. Cases: `tests/pass/parse.crk`, `tests/test_parse.py`.

`parse.unsigned_decimal(text: []u8, limit: u64, detail: mut
parse.DecimalDetail) -> parse.Error!u64` uses the unsigned integer grammar
above with an inclusive upper bound of `limit`. Success leaves the caller's
record unchanged. Failure writes `offset: usize` (zero-based bytes from the
start of text), `at_end: bool` (offset equals text.len) and `found: u8` (the
byte at offset, or zero at end). Empty input points to the end. BadCharacter
points to the first non-digit after the optional sign, or the end for a lone
sign. NumberOutOfRange points to the minus sign for negative values or the first
digit that puts the prefix above limit. No input borrow survives in the
record. See [error context](docs/reference/error-context.md).

`parse.signed_decimal(text: []u8, lower: i64, upper: i64, detail: mut
parse.DecimalDetail) -> parse.Error!i64` accepts signed decimal integers
in the inclusive interval from `lower` through `upper`. Success leaves the
record unchanged. Failure copies the same fields as `unsigned_decimal`.
Syntax errors take precedence, with the same Empty and BadCharacter
locations. For well-formed input, an empty interval gives NumberOutOfRange at
the end. Otherwise NumberOutOfRange points to byte zero if the sign (including
an implicit plus) excludes the interval, to the first digit that puts the
magnitude above the allowed maximum for that sign, or to the end if the
magnitude falls short.

## JSON library

`core:json` validates complete UTF-8 JSON values without allocating.

- `parse(data: []u8) -> json.Error!json.Value` returns the top-level `kind`
  (`Null`, `Boolean`, `Number`, `String`, `Array`, `Object`) and `raw`, a
  read-only view of the input excluding surrounding JSON whitespace (space,
  tab, CR and LF). The entire value, including any nested values, is checked.
- Strings accept UTF-8, the JSON escapes and four hexadecimal digits after
  an escaped `u`. Escape sequences retain their spelling, including individual
  escaped surrogate code units. Numbers accept optional minus, the JSON
  integer grammar, fraction and exponent, preserving their spelling without
  imposing a numeric range. Duplicate object keys are syntactically valid.
- At most 64 arrays or objects may be open simultaneously, including empty
  containers. A fixed stack holds their closing delimiters. Excess nesting
  fails with `NestingLimit`, malformed grammar with `InvalidSyntax`, and
  malformed UTF-8 with `InvalidUtf8`.
- `write_array(data, values, mut out)` takes a slice of `json.Span` records.
  Each span selects the half-open byte range `data[start..end]` containing
  one complete JSON value. `write_object(data, members, mut out)` takes a
  slice of `json.Member` records with `key` and `value` spans. Keys must be
  quoted JSON strings. Both operations preserve the selected bytes, order
  and duplicate keys, including when spans repeat. The enclosing container
  counts toward the nesting limit. Reversed or out-of-bounds spans fail with
  `InvalidSyntax`. All errors leave the output unchanged. Success returns
  the byte count and leaves subsequent bytes unchanged.
- `string_size(data, available)`, `string_array_size(data, values, available)`
  and `string_object_size(data, members, available)` return `json.Error!usize`.
  Each returns the exact byte count of the corresponding string writer,
  including quotes, escapes and delimiters, with the same validation and error
  order as a destination of `available: usize` bytes. They allocate nothing.
- `write_string_array(data, values, mut out)` and
  `write_string_object(data, members, mut out)` accept the same span types
  and treat each selected byte range as raw UTF-8. Both keys and values
  are quoted and escaped as by `write_string`. Empty spans produce empty
  strings. Each span must be valid UTF-8 on its own. Span bounds, order,
  duplicate keys, byte counts and unchanged output on failure follow
  `write_array` and `write_object`. See [string containers](docs/reference/json-string-containers.md).
- `children(data) -> json.Error!json.Children` validates one entire array or
  object before the loop starts. Bind the result to a name, then use
  `for child in entries`. Each `json.Child` holds a `key` slice and a `value`
  of type `json.Value`. Object keys retain their original quotes and escapes.
  Array keys are empty slices. The view and its items borrow the input.
  Each traversal scans forward in source order and preserves duplicate keys.
  Empty containers yield no items. Scalars fail with `InvalidSyntax`.
  `container_kind(ref entries)` returns `Kind.Array` or `Kind.Object` in
  constant time, including for empty containers.
  See [iterating JSON](docs/reference/json-children.md).
- `visit(data, visitor)` validates a complete array or object, then calls
  `visitor(key, child)` for each immediate child in source order until it
  returns false. The callback has type `ref fn([]u8, Value) -> bool`.
  Keys are borrowed quoted strings for objects and empty slices for arrays.
  Duplicate keys are visited individually. Scalars fail with `InvalidSyntax`.
- `array_at(data: []u8, index: usize) -> json.Error!option.Option(json.Value)`
  validates a complete array and borrows the immediate element at the
  zero-based index. Its `raw` view preserves the original spelling, excluding
  surrounding whitespace. An absent index yields `None`, and a JSON null
  yields `Some`. Non-arrays fail with `InvalidSyntax`. The usual
  UTF-8, syntax and depth checks also apply after the selected element.
  The outer array counts toward the 64-container limit. Each call checks
  the whole input, so use `children` or `visit` for a full traversal.
- `lookup(data, key) -> json.Error!option.Option(json.Value)` validates
  a complete object and a UTF-8 search key. It returns the first immediate
  member whose decoded name matches the key byte for byte, without Unicode
  normalization. The value borrows its original spelling from `data`.
  A missing key yields `None` and a JSON null yields `Some`. Non-objects
  fail with `InvalidSyntax`. Unpaired surrogates in keys examined up to
  the first match fail with `InvalidUtf8`. No key-sized scratch space is
  required.
- `validate_pointer(path: []u8) -> json.Error!void` checks the UTF-8 string
  form of a JSON Pointer. The empty path selects the root. Each token begins
  with `/` and may be empty. Inside a token `~0` means `~` and `~1` means
  `/`. Invalid UTF-8 fails with `InvalidUtf8`. A missing initial slash or
  any other use of `~` fails with `InvalidSyntax`.
- `pointer(data: []u8, path: []u8) -> json.Error!option.Option(json.Value)`
  checks the complete document, then the complete pointer, then descends.
  Each object step follows the decoded key rules of `lookup`. Array steps
  use zero-based decimal indices without signs or leading zeros except
  `0` itself. Missing keys, invalid or absent indices and steps through
  scalars yield `None`. A selected value, including null, yields `Some`
  with its original spelling borrowed from `data`. See
  [JSON Pointer examples](docs/reference/json-children.md#selecting-a-nested-value).
- `decode_string(data, mut out)` validates one JSON string and returns the
  count of decoded UTF-8 bytes written. Escaped surrogate pairs combine into
  a single scalar. Unpaired surrogates fail with `InvalidUtf8`, non-strings
  with `InvalidSyntax` and short buffers with `NoRoom`. Errors leave output
  unchanged.
- `write_string(data: []u8, out: mut []u8) -> json.Error!usize` writes the
  quoted JSON representation of UTF-8 bytes and returns the number of bytes
  written. It escapes quotes, backslashes and control bytes (as lowercase
  hexadecimal `\u00xx` escapes). Invalid UTF-8 or insufficient space
  (`NoRoom`) leaves the output unchanged, and success leaves bytes beyond the
  returned count unchanged.

### Incremental JSON lines

`core:json_lines.new(mut scratch)` returns a reader borrowing a byte slice.
Every line may contain at most `scratch.len` bytes, including CR and other
whitespace but excluding LF. The first excess byte fails with `LineTooLong`.
Empty LF and CRLF lines are skipped. Pass each chunk to
`json_lines.feed(mut reader, chunk, last, visitor)`. Set `last` at EOF,
possibly on an empty chunk, to process a final unterminated record.
Each nonempty line passes through `json.parse` before the synchronous
visitor receives a borrowed `json.Value`. The visitor returns
`json.Error!bool`. False pauses after that record including its delimiter.
The result counts consumed bytes in this chunk. Resume with the remaining
suffix and the same final flag. The suffix has not yet been validated.
Discard the reader after any parsing or visitor error. Earlier callback
effects remain visible. See [streaming JSON](docs/reference/json-children.md).

### JSON numeric conversions (`core:json_number`)

Import `core:json_number` for numeric conversions. These functions allocate
nothing and return errors from `json.Error`. Importing `core:json` alone
does not load the numeric parser or its floating-point tables.

- `read_i64(data)`, `read_u64(data)`, `read_f32(data)` and `read_f64(data)`
  validate a complete JSON number and convert it with the corresponding
  `core:parse` conversion. Integer reads reject fractions and exponents with
  `InvalidSyntax`. Negative zero converts to zero for both integer types.
  Floating-point reads round once to the target precision, ties to even.
  `read_f32` does not pass through `f64`. Underflow preserves the sign of
  zero. Overflow of any target type fails with `JsonNumberOutOfRange`. Syntax
  validation alone imposes no numeric range limit.
- `write_i64(value, mut out)` and `write_u64(value, mut out)` write decimal
  digits with a leading minus for negative values and return the byte count.
  A short buffer fails with `NoRoom` without modifying any bytes.
- `write_f32(value, mut out)` and `write_f64(value, mut out)` write a
  finite JSON number that reads back with identical bits at the original
  precision. Negative zero is written as `-0`. A 24-byte slice is sufficient
  for either width. Success returns the number of bytes written and leaves
  the remaining bytes unchanged. NaN and infinities fail with `JsonNumberOutOfRange`
  and insufficient capacity fails with `NoRoom`. Errors leave the entire
  output unchanged.

## Sorting library

`core:sort` sorts `mut []T` in place in the order of `T: Ordered`, without
allocating and in O(n log n) at worst. `unstable(mut items)` may move equal
elements; `stable(mut items, mut scratch)` keeps their order and needs a scratch
slice at least as long.

Its elements are copied while they move. For a `Buffer(T)` whose elements own storage use
`sort_by.unstable_owned` below.

`core:sort_by` has the same two sorts with the order as a last argument,
`before: ref fn(ref T, ref T) -> bool`, true when the first sorts before the
second:

```
sort_by.unstable(mut points, fn [ref rank](a: ref Point, b: ref Point) -> bool {
    return rank[a.x] < rank[b.x]
})
```

It must be a strict weak ordering; any other gives some permutation of the
elements, never a lost or repeated one. The closure is specialised into the
sort, so its calls are direct.

`sort_by.unstable_owned(mut items, before)` sorts a `Buffer(T)` whose elements own
storage. They have no mutable slice and cannot be held in a local while others
move, so it exchanges them with `buffer.swap`: none is copied or dropped. It is
not stable.

## Random numbers library

`core:random` supplies a deterministic, seedable generator (xoshiro256** seeded
through splitmix64). The generator is pure library code on `core:`: no OS, no
allocation and no global state. The caller owns the `random.Random` value and passes it
as `mut`; the same seed gives the same sequence on every backend.
`from_seed(seed)` makes one, `next_u64` returns 64 bits, `below(mut rng, bound)`
a value in `0..bound` without modulo bias (R005 for a bound of 0), `next_f64` an
`f64` in [0, 1) and `shuffle(T, mut rng, mut items)` a uniform permutation. It is
not for cryptography.

`random.next_bytes(rng: mut Random, into: mut []u8)` fills caller storage
from successive `next_u64` words in little-endian order. Each call discards
unused high bytes of the last word. An empty slice consumes no words.
This deterministic operation needs no host capability.

`random.access(system: ref Host) -> host.RandomAccess` derives a narrow,
affine capability from the root without reaching the host. The token carries
one right, to fill bytes, and owns no resource. Multiple leaves may be derived
from a full root. Only `core:host` constructs the token or reads its private
rights. Derivation does not change `Host` layout or minting.

`random.fill(source: ref host.RandomAccess, into: mut []u8) -> random.Error!void`
borrows the destination exclusively and fills it entirely from the host
random source, without Crank allocation or any change to the slice length.
An authorized empty request succeeds without contacting the host. Missing
rights fail with `RandomNotAllowed` before touching memory, even for an empty
request. The wrapper issues requests of at most 65,536 bytes, stopping at the
first failure. No successful short fill or replacement source is allowed.
On provider failure the requested bytes are unspecified; bytes outside the
slice remain unchanged. `RandomNotAllowed` also covers explicit provider
refusal, `RandomUnavailable` an absent or unsupported provider, and `Failed` other
provider failures.

Reachable calls to `fill` use the `random` permission and are host I/O effects
(ineligible for native parallel task execution or freestanding builds).
Capability derivation alone and seeded generator operations have no such
effect. The core-only intrinsic `host_random_fill(mut into: []u8) -> i32`
reports 0 on complete fill, -2 for unavailable, -5 for denial and -1 for other
failures. Any other nonzero status is a failure. The operation makes no
changes to existing deterministic generator or map seeding semantics.
See [docs/reference/random.md](docs/reference/random.md). Cases:
`tests/pass/random.crk`.

## Byte regular expressions library

`core:regex` compiles a bounded, case-sensitive byte pattern with
`compile(raw: []u8) -> regex.Error!regex.Pattern`. The private pattern
representation owns its contents and has no lifetime dependency on `raw`.
`is_match(ref pattern, input)` reports whether a contiguous substring matches;
`full_match(ref pattern, input)` requires the whole input. Empty matches are
allowed, including at the end of the input. `find(ref pattern, input)` returns
`option.Option(regex.Match)`. The `start` and `end` fields are half-open byte
offsets of the longest match at the earliest start position, independent of
alternative order. No UTF-8 validation or decoding is performed.

`regex.escape_literal(input, mut out) -> regex.Error!usize` writes a complete
literal pattern for the input bytes. It prefixes each byte in `\.*+?[]^$()|{}-`
with a backslash and copies every other byte unchanged. The result is the
written prefix length. Bytes beyond that prefix remain unchanged. Each byte
costs one atom, so inputs over 64 bytes fail with `RegexTooLarge` before the
output size check. Insufficient capacity fails with `NoRoom`. Both failures
leave the entire output unchanged. Escaping takes linear time and fixed
storage with no allocation or host effects.

Start a non-overlapping search with `regex.cursor()`. Each call to
`regex.next_match(ref pattern, input, mut position)` uses the same pattern
and input and returns the same type as `find`. Anchors and byte offsets
refer to the original input. The next search starts at the previous end,
advancing one extra byte after an empty match. An empty match at the end
or a failed search exhausts the cursor. Subsequent calls return `None`.
A cursor stores no borrows. Repeated searches can take quadratic time
in the input length for a fixed pattern.

`regex.split(ref pattern, input) -> regex.Split` copies the bounded pattern
and borrows the input. Each iteration starts a fresh match cursor and yields
read-only `[]u8` views between successive separators, including the prefix
and the final suffix. Each match adds one field to the initial one, even for
empty input. Leading, adjacent and trailing separators preserve empty
fields. A zero-width separator consumes no bytes, so the byte skipped by the
search cursor belongs to the following field. Splitting uses fixed storage
and requires no allocation.

`regex.split_limit(ref pattern, input, limit: usize) -> regex.LimitedSplit`
has the same borrowing and separator rules as `split` and returns at most
`limit` fields per iteration. Zero yields no fields. One yields the entire
input, even if empty. For a positive limit the iterator searches for at most
`limit - 1` separators and yields the remaining suffix as the final field,
including any later separators. Empty fields count toward the limit.

`regex.replace_all(ref pattern, input, replacement, mut out) -> regex.Error!usize`
copies unmatched bytes and substitutes the literal bytes of `replacement` for
each match that a fresh cursor would return. Empty matches insert the
replacement without consuming the byte skipped by the cursor. The function
only searches the original input. It returns the number of bytes written
without a terminator. Bytes beyond the result remain unchanged. Insufficient
space fails with `NoRoom` and leaves the entire output unchanged. Replacement
uses fixed working storage and takes at most two cursor passes plus time
linear in the bytes written.

The bounded form
`regex.replace_limit(ref pattern, input, replacement, mut scratch, mut out) -> regex.Error!usize`
replaces at most `scratch.len` matches, counting empty matches. It stores
offsets in the caller's mutable slice of `regex.Match` during one cursor
pass, then copies the remaining suffix unchanged after the substitutions.
Zero slots copy the input without searching. The byte rules and output
guarantees of `replace_all` apply, including no output writes on `NoRoom`.
Scratch contents are unspecified on success or error. The operation
allocates nothing. A single search can examine the full remaining input.

The grammar allows alternatives separated by `|`. Each concatenates literals,
dot (any byte except LF), byte
classes (inclusive ranges and leading-`^` negation), and escaped punctuation
or `n`, `r`, `t`. Each atom may have one of `?`, `*`, `+` as its quantifier.
The optional anchors `^` and `$` require strict input boundaries for their
own alternative. If there is a separator, each alternative must contain at
least one consuming atom. The 64-atom limit applies across all alternatives.
`regex.Error` is `Malformed` for invalid syntax, `Unsupported` for unsupported
constructs, and `RegexTooLarge` above 1024 pattern bytes or 64 consuming atoms.
Grouping, counted repetition, shorthand classes and captures are
outside this slice.

For `m` atoms and `n` input bytes, matching visits at most `m` states per input
byte, taking O((m + 1)(n + 1)) time with fixed storage. Boolean queries use
up to 65 boundary states. Offset queries track the earliest viable start for
each of up to 64 atoms across all alternatives. They can stop once no path
can extend the selected match or begin earlier. No backtracking, recursion,
allocation or host effects occur in either compilation or matching.
See [docs/reference/regex.md](docs/reference/regex.md) for precise byte syntax
and errors. Cases: `tests/pass/regex.crk`.

## Float sum and dot library

`core:float` adds up `f32` or `f64` slices in one fixed order, so the result has
the same bits on every backend and Clang may still vectorise the loop without
reassociating:

```
float.sum(comptime T: Type, items: []T) -> T
float.dot(comptime T: Type, left: []T, right: []T) -> T
```

The order is part of the contract, for `n` elements:

- `n > 128`: split at `half = n / 16 * 8` (half of `n`, rounded down to a
  multiple of eight). The result is the sum of the first `half` elements plus
  the sum of the rest, each in this same order.
- `n <= 128`, a run: eight lanes start at `0.0`; lane `j` adds
  `items[8k + j]` for each full block `k` of eight, in rising `k`. The lanes
  are then added as `((a0 + a1) + (a2 + a3)) + ((a4 + a5) + (a6 + a7))`, and
  the last `n % 8` elements are added to that total from left to right.

The tree over runs is balanced, so the rounding error grows with `log n`
rather than `n`.
`dot` uses the same order over the products `left[k] * right[k]`; each
product is rounded before it is added, never fused. It traps unless the two
lengths match.

An empty slice gives `0.0`. Because a lane starts at `+0.0`, a sum of only
`-0.0` elements is `+0.0`. The result generally differs from a left-to-right
loop in the last bits. Nothing allocates. `T` is `f32` or `f64`, the two
types that implement `float.Float`; any other is E223 at the call
(`tests/reject/core-float-not-float.crk`). Cases: `examples/core-float.crk`,
`tests/test_core_float.py`.

## Elementary functions library

`core:math` has rounding, `min` and `max`, `fmod`, exponentials, logarithms,
`pow`, `cbrt`, `hypot`, and the trigonometric and hyperbolic functions of `f64`.
They are Crank code over the operators and `float.sqrt`, never calls of the
host's library, so every backend gives the same bits; the bits are part of the
module, not of the language, and a later version may round some results better.
No function traps or allocates. Names, special values and measured errors:
[reference](docs/reference/math.md). Cases: `tests/pass/math.crk`,
`tests/test_core_math.py`.

## Propagation context

`base:source` supplies `source.location()`. The compiler replaces the call
with a static `str` containing the source basename, line and column of the
`location` token, separated by colons. Coordinates are one-based and columns count Unicode code points. A generic
function records its definition site in the source module.

[`core:error_context`](docs/reference/error-context.md) records operation,
location and cause strings in a caller-provided mutable slice of frames.
A `catch` block can record `error_name(why)` and rethrow with `fail why`.
The original error remains typed. Frames are ordered by insertion. On
overflow the earliest frames are retained and `truncated` becomes true.
`reset` clears the count and truncation flag. Ordinary `try` records nothing.

## Configuration reference library

`core.config.parse(space: mut Allocator, input: []u8) -> map.Error!ParseResult` demonstrates library composition
without additional language syntax. It validates UTF-8 first, parses a strict
sectioned quoted-value format, and returns either owned source-order entries or
a typed diagnostic with original-byte half-open spans. Allocation failures use
the outer error union. Results retain no borrow of the input. The [format and
report protocol](docs/reports/config-format.md) define syntax, precedence and output;
this is not a TOML implementation or a persistent validated Text abstraction.
An index finds duplicate keys. It and the entries live in `space`, so an arena
holds both.

`config.parse_located(space: mut Allocator, input: []u8, place: mut Location) -> Error!owned_list.List(Entry)`
is the same parser with a caller-owned location. `config.Error` is `map.Error`
with `Syntax` and `InvalidEscape`. It returns owned entries. Success and `OutOfMemory` leave `place` unchanged.
`Syntax`, `InvalidEscape` and `DuplicateKey` set it to the diagnostic start.
`InvalidUtf8` sets it to the first byte of the first invalid or incomplete
sequence. The copied fields are zero-based `offset: usize` and one-based
`line: u64` and `column: u64`. Each LF begins a line and columns count
bytes. `location()` returns all zeroes. See
[error context](docs/reference/error-context.md).

## Owning boxes

[`core:box`](docs/reference/box.md) stores one value in a private
`Buffer(T)` slot. `box.new` takes an explicit allocator and consumes its
value even on allocation failure. `box.inspect` lends the value to a scoped
callback. `box.replace` returns the displaced value, and `box.take` consumes
the box and returns its contents. Dropping the box cleans up its remaining
element and storage. Buffer element restrictions and arena lifetimes apply.

## Allocation domains

`Arena` is an opaque owner. `mut a = try arena(mut heap, bytes)` creates a positive
hosted budget with a block of the system allocator `heap`; another allocator there is E172.
`buffer.reserve(T, mut a, capacity)` returns an empty-prefix
`mem.Error!Buffer(T)` for a supported finite storage element type, and `arena_remaining(mut a)` reports
unused bytes. Each carve charges a 16-byte header plus 16-byte-rounded payload;
zero-capacity reserves still own a header and retain their originating domain.
Existing buffer growth stays in that domain and is transactional on failure.
`clone(mut a, value)` copies into the arena; `clone(mut heap, value)` out of it.

A fallible factory may return a fresh hosted arena with `return try arena(...)`
or forward another such factory through `try`. A record may hold a fresh
hosted arena in a direct field. Consume the record by destructuring and
move the unopened field into a mutable local before allocating from it.
Active arenas and arenas backed by borrowed storage cannot be transferred.
See [arena ownership](docs/reference/arenas.md).

`arena_reset(mut a)` is a standalone operation on a local arena.
The checker accounts for dependent owners and live views after drop
insertion. Implicit arena destruction has the same obligation. Helpers may borrow `mut Arena` to allocate and return
rooted owners through checked typed return/store summaries. Nested records, enums,
containers and normalized mutable iteration retain component provenance.
Copies of scalar values can escape normally. Unsupported alias or escape forms
remain rejected; see docs/reference/arena-collections.md.

There are eight live arena slots per instance, 256 in a native build with C exports
(64 when freestanding); without a free slot, creating an arena fails with
`allocation failed`. `live_allocations()` counts both
backing storage and carved blocks. Releasing a carve does not restore bump space;
reset requires no live children. Runtime tags route live blocks but do not detect
all stale pointers after address reuse. Static provenance establishes safety.
A slot can be used again without limit: its generation wraps, so the check of a token
that unsafe or provider code kept past the arena's release may miss once in a full
cycle. No safe program can keep one.
Fixed local byte-array backing is supplied by `arena_from_slice(mut backing)`.
Its exclusive loan lasts until actual Arena destruction; reset retains the loan.
Reset/drop scrub the used prefix, preserving the untouched tail. Such arenas
require no heap-backed storage. See docs/reference/fixed-regions.md.
See [Hosted arenas](docs/reference/arenas.md) for precise errors and validation limits.


## Borrowed allocator authority

`Allocator` is a builtin authority: a `mut` parameter, or a local made by `allocator_of`. A direct mutable Arena,
SystemAllocator or forwarded Allocator can supply it. `system_allocator()`
constructs an opaque local System authority. The authority names where fresh
storage comes from, and it is the first argument after the types:

| Call | Result |
| --- | --- |
| `buffer(T, mut allocator, length)` | `length` zeros of a numeric `T` |
| `buffer.fill(mut allocator, length, value)` | `length` copies of `value` |
| `buffer.reserve(T, mut allocator, capacity)` | an empty buffer |
| `clone(mut allocator, value)` | a copy of a buffer or a slice |
| `slab_reserve(T, mut allocator, capacity)` | an empty slab |
| `byte_builder.with_capacity(mut allocator, capacity)` | an empty builder |
| `arena(mut heap, bytes)` | an arena; `heap` is a system allocator |

No call falls back to the system heap: one that names no allocator is E108. The
library has the same rule: a function of `base:` and `core:` that makes storage takes
`allocator: mut Allocator` after its types, or adds to an owner of the caller and
allocates where that owner is. None calls `system_allocator()`. The
operand is `mut` and a name, so `mut system_allocator()` in place is E172. A
provider known at compile time is called directly, so naming the system heap
costs nothing at run time. Existing owners continue to grow and release through their original domain.
Authorities cannot be copied, returned, cast, compared, stored or deferred.

`mut space = allocator_of(mut owner)` names the allocator that holds the storage
of a Buffer, a ByteBuilder or a Slab, so a function that adds to a container can put
the new blocks beside the old ones without another parameter:

```
fn add_name(names: mut Buffer(Buffer(u8)), name: []u8) -> Error!void {
    mut space = allocator_of(mut names)
    try buffer.push(mut names, try clone(mut space, name))
}
```

The result is an `Allocator` local. It allocates and frees and does nothing else:
it cannot reset or end an arena. The owner is lent with `mut`; until the last use
of `space` it cannot be changed, moved or dropped (E172), but it can be read. In the
example the copy is made before the push starts, so the push is after the last use. What
`space` allocates depends on the arena of the owner, also through calls, and a task
that uses it uses that arena. Effect reports count it as an allocation.
Provider resource effects are tracked separately from owner lifetime provenance.
Freestanding programs must prove all reachable allocations fixed-region-only,
and emitted Wasm must have zero imports, no memory.grow and fixed memory limits.
See docs/reference/allocator-authority.md for the closed-provider boundary.

## String map removal

`map.contains` and `set.contains` take a shared reference. An existing shared
loan may remain live across a membership query. See the
[collection migration guide](docs/guides/collection-operations.md).

In [`core:map`](docs/reference/map.md), `map.take_ordered(V, mut m, key)`
removes an entry and transfers its value to the caller, preserving the
relative iteration order of all surviving entries. Like `take`, it compares
key bytes without validation. A missing or malformed key returns
`KeyNotFound` and leaves the map unchanged. Ordered removal needs no extra
allocation. It can shift the remaining suffix and scan the full index.
Ordinary `take` and `remove` fill the gap with the last entry. Reinserting
an absent key appends it.

## Nominal key policies

`keypolicy P(K) { hash: h, equal: eq }` registers canonical checked functions
for concrete K: h(K)->u64 and eq(K,K)->bool. P is a nominal type, retained
in `core.key_map.Map(K,V,P)` and `core.key_set.Set(K,P)`. Policy intrinsics lower
to direct calls; `key_policy_check(P,K)` becomes constant true after validation.
Invalid registrations/type pairing report E184, forbidden transitive policy
effects E185. Hash/equality laws remain a documented caller obligation.
K may also own its storage, as `text.Text` does: hash and eq then take `ref K`.
See docs/reference/key-policies.md.

## Structured tasks (slice C1)

Slice C1 of [docs/design/concurrency-design.md](docs/design/concurrency-design.md) runs
tasks under an executor that the program chooses.

| Executor | Tasks |
| --- | --- |
| `task.sequential()` | each runs to completion at its `spawn`, on the caller's stack |
| `task.parallel(host)` | native `--threads N` permits up to `N` participants including the caller. Ordinary Wasm and interpreter runs execute sequentially. |

Threads are authority, so `task.parallel` borrows the `Host` (E309 without it). The
executor is a copyable value of type `task.Executor`: a library takes one as a
parameter and cannot start threads by itself. No number converts to it (E103), and
code that calls `task.parallel` uses the permission `threads`. Independent
computations keep their results across executors. The order of competing
atomic operations can vary, including which task wins a compare-exchange.

The experimental [Wasm worker command](docs/reference/wasm-workers.md)
runs eligible groups with the caller and one to eight Node
workers. Clang Wasm is the default. `--wasm-backend direct` selects Direct
Wasm. Both use shared memory and Wasm atomic instructions for
`base:atomic` cell loads, stores, swaps, compare-exchanges and wrapping adds.
Workers can receive and return plain, non-affine records whose fields
are integers, floats or booleans. Workers reject nested groups and worker-side
allocation. The caller has bounded storage for directory paths. Ordinary
Wasm builds remain sequential.

On Linux, macOS and Windows, both Node runners support independent file reads,
positioned reads, writes, syncs and metadata queries. Use `--read-file PATH`
for one read-only open of a stable file. Use `--read-dir PATH` or
`--write-dir PATH` for directory access. Open writable files through a
writable directory grant. Path grants use exact host spellings and the
host rejects duplicate preopened file identities. Before dispatch, the
host checks that grouped file handles refer to distinct regular files.
Groups must have independent loans and disjoint writable storage. The
caller can list a granted directory with `dir.entries`, and directory
operations retain the rights of their parent.

`--stdin`, `--stdout` and `--stderr` grant individual streams. A group
can combine one supported stream call with independent compute and file
operations where the host supports their grants. `fs.read_cancellable`,
`fs.read_at_cancellable`, `fs.write_cancellable`, `io.read_cancellable`
and `io.write_stream_cancellable` check a captured `task.Cancel` before
starting I/O. The [worker I/O contract](docs/reference/wasm-workers.md#cancellable-file-and-stream-operations)
describes which waits support live deadlines. A completed prefix of a
write is never rolled back.

Clang excludes recursion. Direct supports guarded recursion on a separate
64,512-byte stack per participant. The caller initializes fresh fixed shared
memory once. Workers start on demand.
Cancellation tokens carry their value at spawn. Published work is never
retried. After 65,535 submissions, later groups run on the caller. A worker
trap, timeout or invalid completion fails the invocation. Its shared memory
is discarded after teardown.

[Runtime-sized batches](docs/reference/work.md) use a fixed number of
structured tasks. `work.batch(count, grain)` creates a caller-owned range
of `u32` indices, rejecting zero grain. Each successful `work.claim`
reserves a disjoint half-open chunk of up to `grain` indices. An empty
chunk ends admission. Only the first `work.cancel` before exhaustion
succeeds. It atomically closes admission and preserves the claimed prefix.
Workers retain their existing chunks. Only joining establishes completion.
The batch and other values containing inline atomic cells may be moved
or borrowed. Copying an inline cell, including through private fields
or bulk buffer operations, is forbidden.

The opt-in `work.adaptive_grain(count, participants)` computes a positive
`u32` grain from two `u32` arguments. The participant hint includes the
caller and zero means one. The experimental heuristic rounds up the count
divided by four times that hint, with a minimum grain of one.
`work.adaptive_batch(count, participants)` passes that grain to
`work.batch` once at creation. The hint grants no threads and does not
change claim or cancellation semantics. Explicit grains remain unchanged.

For uneven workloads, `work.bounded_grain(count, participants, maximum)`
returns the smaller of the adaptive grain and the caller's `u32` maximum.
A zero maximum gives zero. `work.bounded_batch(count, participants, maximum)`
passes the result to `work.batch`, so a zero maximum fails with
`Error.ZeroGrain` even for an empty range. The cap limits indices per
claim. It cannot guarantee equal processing time.

A `work.Team` wraps an existing executor. It grants no additional threads.
Inside a task scope, `work.submit(move team, move plan)` transfers the team
and a batch into a single pending submission. Workers borrow
`ref pending.jobs` through ordinary named spawns. The caller retains
ownership of the submission and output storage. Cancelling admission does
not end a loan. After joining the borrowers, the caller may recover the
team with `work.finish(move pending)` and submit another batch. Ordinary
task ordering, failure and scope-exit rules apply to each generation.

```
try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
    let a = try spawn tasks, checksum(left)
    let b = try spawn tasks, checksum(right)
    total = try task.join(move a)
}
```

- `task_scope` is error-valued and is written `try task_scope` (E306).
  `return`, `break` and `continue` cannot leave the block (E307).
- `spawn scope, f(args)` takes a direct call to a named function (E301)
  that declares no `using` (E302), inside the block of the scope it names
  (E300). The handle has the layout of the function's `E!T` result.
- `task.join(move handle)` is the only use of a handle, and `spawn` the
  only use of a scope name (E303). At the closing brace the tasks not
  joined explicitly are joined in spawn order and the first error is the
  scope's result; an error leaving the body propagates at its own `try`.
- What a task may share is checked the same way for every executor, see
  [What tasks may share](#what-tasks-may-share).
- `task.parallel(host)` runs consecutive spawns together. A spawn that reads
  `live_allocations()`, or with an argument that can fail, first waits for the
  pending ones. A task can run beside others when the compiler can account for
  its computation, storage and shared atomic accesses. Printing, opening an
  arena or using the host keeps it on the caller at its spawn, with the
  guarded file operations below. A native task may open scopes of its own,
  and their tasks use the same threads. `crank effects FILE` lists
  every spawn under `tasks`, with the tasks it runs beside or the reason that the caller
  runs it. That
  counts also when the source does not show the call: a trait method, the methods of a
  `for` loop, a generic function, a closure or a `Cleanup` body. A call of a function that only
  the running program knows keeps the task on the caller too. So does `fail_fast` when it
  could skip the task or a later one. The compiler can keep a task on the
  caller when its estimated work costs less than pool submission. It can
  estimate a scalar leaf with one straight-line range of 1 to 16 iterations.
  A direct spawn in the same source file can supply literal bounds through
  unmodified scalar parameters. The compiler disables this substitution
  across a run of adjacent spawns containing a mutable resource parameter
  so a mixed I/O group can keep its compute peer. The estimate grants no
  guarantee of parallel execution. See the [measured task costs](docs/status/production-readiness.md#task-grain-and-http-progress).
  The caller runs its own tasks before the
  pending ones, so such a task may print or trap before an earlier one traps. Of the
  tasks that run together, the report names the trap that comes first in source order. With
  `--memory-limit` every task runs on the caller, since which allocation meets
  the bound depends on their order. The `module.so` of such a build stays loaded
  after `dlclose`, because its workers never end.
- With `crank build --target native --threads N --parallel-io`, hosted
  Linux, macOS and Windows builds may run groups of 2 to 32 independent file
  operations together. A group can repeat or mix direct calls to the
  bundled `fs.read`, `fs.read_at`, `fs.write` and `fs.sync`. A complete
  `task.parallel(host)` scope must use `join_all`, adjacent spawns and
  implicit joins in spawn order. Each call takes a separate named mutable
  file. Reads take named mutable destinations and `read_at` takes a literal
  or named offset. Writes take a string literal or a named `[]u8` slice.
  The compiler checks exclusive loans for overlap, including the storage
  behind borrowed inputs. Writes can share read-only inputs.
  The build requires at least one eligible group and N of at least two.
  It excludes `--memory-limit`, `--emit c`, `--parallel-file-reads`,
  `--parallel-file-writes` and `--file-read-deadlines`.
  The option grants no permissions. The host must keep inputs stable,
  give exclusive access to outputs, ensure independent storage and failure
  budgets and allow inter-file effects to occur in any order. The runtime
  checks read rights for reads and write rights for writes and syncs.
  Every held file must be regular and distinct by device and inode.
  If a check fails or no worker can start, the entire group runs on the
  caller in spawn order. All calls finish before the first error propagates
  in spawn order. No call is replayed or rolled back. See
  [parallel file I/O](docs/design/threads-and-task-io.md#parallel-file-io).
- Native Linux, macOS and Windows launchers can supply up to eight
  [independent TCP grants](docs/reference/net.md#independent-native-grants).
  Each slot identifies a distinct preconnected TCP socket with a checked
  peer and can be claimed only once. In eligible `--parallel-io` groups,
  a suspended transfer releases its execution slot while retaining its
  connection and buffer loans until join. Resumption preserves the
  transferred prefix and the original deadline.
- With `crank build --target native --threads N --parallel-file-reads`,
  hosted Linux, macOS and Windows builds may run two to eight independent reads
  together. The flag requires at least two threads and excludes
  `--memory-limit` and `--emit c`. It grants no permissions. The entire
  `join_all` scope must use `task.parallel(host)` and consist of two to eight
  adjacent direct spawns of bundled `fs.read` or `fs.read_at` followed by
  implicit joins. Adding `--file-read-deadlines` admits a second form
  described under [file read deadlines](docs/design/threads-and-task-io.md#file-read-deadlines).
  The compiler must prove independent loans and safe capture
  for every spawn. Each held file must be readable, regular and distinct
  from every other file by device and inode. Refusal before dispatch keeps
  the whole group on the caller in spawn order. All reads finish before
  the first error propagates in spawn order. This read option keeps writes sequential.
  Keep all files stable through the group and allow reordered access times.
  Omit the flag if those conditions cannot be met. See the
  [read group rules](docs/design/threads-and-task-io.md#t3a-guarded-read-pairs).
- On hosted Linux, macOS and Windows, native `--parallel-io` also accepts
  [mixed groups](docs/design/threads-and-task-io.md) of adjacent direct
  network operations, independent file operations and
  eligible computation under `join_all`. Separate `net.Reader` and
  `net.Writer` loans allow concurrent receive and send.
  A blocked single or exact transfer yields to ready siblings. The coordinator
  polls the combined readiness interests and rechecks signals and deadlines
  on wake. A successful short single transfer completes the call. Exact
  operations retain their prefix. Regular file operations can still block
  until the host returns. Every capture stays live through the group wait.
- Both Node Wasm worker backends support [independent TCP grants](docs/reference/wasm-workers.md#independent-tcp-grants)
  through the connected stream launcher. Each validated slot has one
  claim across all instances and stays retired after close. A group
  with more tasks than lanes can rotate direct spawns of
  `net.read_grant_suspending`, `net.write_grant_suspending`,
  `net.read_exact_grant_suspending` and `net.write_all_grant_suspending`.
  Each parked frame retains its loans, deadline and partial progress.
  A group with at least one of these transfers may also include direct
  `fs.read` or `fs.read_at` or user file functions on explicitly granted
  regular files. Each file task finishes in one synchronous turn and may outlast a socket
  deadline. Independent compute tasks that satisfy the worker effect
  and loan checks may also run in these rounds. Each must finish without
  waiting for a sibling. A long computation can delay a deadline check.
  Completed operations are never repeated. If file identity
  checks refuse parallel execution, the caller runs the rounds alone.
  Other independent grant groups require one lane per task including
  the caller.
- On native hosts with [independent TCP grants](docs/reference/net.md#suspended-grant-transfers),
  direct `net.read_grant_suspending` and `net.write_grant_suspending` spawns
  in an eligible parallel I/O group can release their execution slot while
  waiting for readiness. Each returns the byte count of the first successful
  transfer, including a short transfer. The exact variants retain caller
  progress across steps. A parked frame keeps its loans until join.
- Native parallel I/O and both Node Wasm worker emitters accept
  [user-defined I/O tasks](docs/design/threads-and-task-io.md#user-defined-io-tasks).
  Each task borrows one held file, connection, split direction or independent
  socket grant. The resource may occupy any parameter position. The compiler
  checks the full call graph, including cleanup and the union of required
  file rights. A body can branch, loop, call other functions, perform
  multiple transfers and return a scalar or void with or without a typed
  error. File tasks can run alongside eligible computation. With a user
  file task or a compute sibling, explicit joins after the last spawn can
  collect individual results. A task enters its body once. A suspended task retains its local
  values and all outstanding cleanup. A scope may run repeatedly in a
  loop or match arm with fresh frames on each visit.
  Native general network groups reserve one guarded stack per task before
  starting work. A disabled executor, file guard refusal or unavailable
  stack storage selects source-order execution before dispatch. Node uses
  one execution lane per task for groups containing user network functions.
  Direct resumable calls retain the round scheduling described above.
- On hosted Windows, the file options require exclusive, stable, synchronous
  local disk files opened in binary mode. Windows compares the volume
  serial and full 128-bit file ID of each held file. Missing or uncertain
  identity keeps the group on the caller. A positioned read preserves
  the cursor. A synchronous disk read in progress can outlast its deadline.
- With `crank build --target native --threads N --parallel-file-writes`,
  hosted Linux, macOS and Windows builds may run two to eight independent literal
  writes together. Use this option only with exclusive, stable ordinary
  files, independent storage and failure budgets, and no observation of
  inter-file order, including timestamps. In particular a shared quota
  or low disk space can make the order of writes observable. The option
  grants no rights. It requires N of at least two and excludes memory
  limits, C-only emission and the two read scheduling options.
  The build requires at least one complete function-level `join_all`
  scope with `task.parallel(host)`, adjacent direct spawns of bundled
  `fs.write` on distinct mutable file bindings and string literals,
  then implicit joins in spawn order. Every other scope retains its
  ordinary scheduling. A missing write right or failure to prove the
  held files regular and distinct by device and inode keeps the entire
  group on the caller in spawn order. All writes finish before the
  first error propagates in spawn order. Failed writes can leave a
  prefix on disk. No call is replayed. A blocking call can hold up the
  group indefinitely. See [guarded writes](docs/design/threads-and-task-io.md#guarded-writes).
- `task.Policy.fail_fast`: after a task fails, a later `spawn` of the
  scope does not call its function and its handle holds `task cancelled`.
  `task.Policy.join_all` runs every task.
- `task.Error` has the variants `Cancelled` (`task cancelled`) and
  `DeadlineExceeded` (`deadline exceeded`). The handle of a task that cannot
  fail holds it, and `task.check` returns it. A task with an error enum of its
  own keeps that enum, which includes `task.Error` when the scope can end the
  task before it runs (E311).
  Fixture: `tests/pass/task-errors.crk`.

`crank_lang/frontend/task_forms.py` rewrites the forms into existing statements before
checking, so no backend has a task node and a program without the forms
never loads the module. Limits of this slice, each rejected with E309: a task is bound with `let` and
joined at the top level of its block; a spawn names the innermost scope; the
spawned function has no `comptime` parameter. The compiler recognizes the task forms without an import.
Import `base:task` to name trait bounds explicitly.

### What tasks may share

A spawn lends its arguments to the task. The loan ends at the
`task.join(move handle)` of that task, or at the end of the block. A join
inside `if`, `match`, a loop or the right side of `and`, `or` and `catch` may
not run, so it ends no loan.

| Argument | What other tasks and the caller may do until the loan ends |
| --- | --- |
| a copied value | anything: the task has its own |
| `move` of an owner | nothing: the caller no longer has it |
| a view, `ref`, a `ref` capture, a record or enum that holds a view | read the same storage; changing or moving it is E172 |
| `mut`, a `mut` capture, a `mut []T`, a record that can write through a view | nothing: any use is E172 |
| a `core:host` token with a position, such as `Stream`, or a value that holds one | nothing: any use is E172, also when it is lent by `ref` and through another view or reference field of the same record |
| `host.DirectoryAccess`, `host.AnywhereAccess` or `host.ProcessAccess`, which only start a path or a program (`impl task.Shareable` in `core/host.crk`) | use it too |
| `ref atomic.AtomicCell(T)`, or a `ref` to a record that holds one | load, store, swap, compare-exchange and add to the cell too; every other field stays read-only |

A call may not give one such token twice to a function that uses the two parameters in
tasks that run at once, itself or through its own calls: `both(out, out)` is E172 at the
call. The compiler keeps the pairs of parameters with the function, so the function is
accepted and calls with two different tokens stay legal.

Two properties of a type name these rules. Both live in `base:task`, and the compiler
derives both from the fields; a program does not write `impl` for them:

- `task.Givable`: a value of the type may be moved or copied into a task. Every type
  is, unless a field, element, variant payload, type argument or closure capture at
  any depth is a C pointer or a `CFn`. A spawn argument that is not is E304, and the
  message names the field: "Box is not task.Givable: field p is a C pointer".
  Context values and views of temporaries are E304 too, by the rows below.
- `task.Shareable`: several tasks may hold a `ref` to it at once. Plain data under
  `ref` (read-only), `atomic.AtomicCell(T)`, constants, and the host tokens that
  `core/host.crk` marks with `impl task.Shareable`: `DirectoryAccess`,
  `AnywhereAccess` and `ProcessAccess`. A type that holds a token with a position is not; a second use
  while a task holds it is E172, and the message names the field:
  "Log is not task.Shareable, field out is Stream, which has a position".

After `import "base:task"` both are bounds, as in `where T: task.Givable`; the type
argument meets them by its fields, and one that does not is E223 with the same message.
The import keeps `task.scope`, `task.join` and the other task forms. An
`impl task.Givable` or `impl task.Shareable` in a program is E238. Only a module that
ships with the compiler (`core:`, `base:`, and `vendor:` once it has bindings) may
write one, for a record that wraps a C pointer it has proved safe, with the reason in a
comment; the search for a C pointer then stops at that record.

- A `base:atomic` cell is the one type whose `ref` allows a change: every
  operation of `base:atomic` takes `ref AtomicCell(T)`, so any number of tasks and
  the spawner may hold one cell at once, and each access is one atomic
  operation. Cells accept `bool`, integers, `f32` and `f64`. Floating
  compare-exchange compares IEEE bits, so signed zeros differ and a NaN
  matches only the same bit pattern. Wrapping addition requires an integer.
  A `mut` lend of a cell is still exclusive (E172). `MemoryOrder.acquire`,
  `release` and `acquire_release` still need `unsafe` (E763).
- A loan covers the place that is named: after `mut pair.left` the caller still
  has `pair.right`, and after `mut sums[0]` it still has `sums[1]`, if both
  indices are constants. The element of a `for mut` loop is such a place. An
  element at an index that is computed is not, and neither are two slices of one
  buffer. A function with two `mut []T` parameters can spawn on
  each, and the call that passes `mut items[0..n]` and `mut items[n..m]` proves
  that they are apart. Two view fields are apart because no record can have a
  `mut []T` field over storage that another of its fields reaches: that literal
  is E172, unless the bounds show two ranges that are apart.
- An arena has no lock. A task has every arena that its arguments come from, so
  a second task or the caller that allocates, grows, releases or resets there
  is E172. The end of an owner is a release too: an inner block that ends with
  one, `row.left = ...` where the old value lies there, an unbound value that
  ends with its statement. An owner bound at the top level of the scope's block
  stays until the join instead of its last use, so it is no error. Give each task
  an arena of its own; the system heap is thread-safe.
- A parameter stands for every arena the program passes to it, over all calls: a
  function that is spawned into with two buffers of one arena at one call, or
  with the first at one call and the second at another, is refused. The message
  names those calls.
- A record with several views counts as one: while a task has `total(pair.a)`,
  the storage behind `pair.b` is frozen as well. Pass the slice itself, not the
  field, to keep them apart.
- A constant is never written, so a view of one can be passed anywhere.
- A `defer` of the block runs after its tasks, so it may use what they had. One
  in an inner block runs before that and may not.
- A C pointer, a `CFn`, a value that holds one (also in a closure or a generic
  type) and a slice from `c.slice_from` cannot be passed: nothing says what other
  code does with that memory (E304). A value of a `with` context, and a view of a
  temporary that ends with the statement, cannot either (E304).
- A task that can reach an `extern "C"` function, also through a closure, a
  `Cleanup` body or a function value, is E305: nothing says that the function may
  run on several threads. The code that spawns may call it.

Fixtures: `tests/pass/task-sharing.crk`, `tests/pass/task-lent-places.crk`,
`tests/pass/task-elements.crk`, `tests/pass/task-arena-owners.crk`, `tests/pass/task-constant-views.crk`,
`tests/pass/task-executor.crk`, `tests/reject/spawn-*.crk`, `tests/reject/executor-*.crk`.

## Bounded channels (`core:sync`)

`sync.channel_of(T, capacity, mut allocator)` allocates a fixed-capacity
FIFO for `bool`, `f32`, `f64`, `usize` or signed and unsigned 8-, 16-, 32- or 64-bit integers.
`sync.channel(capacity, mut allocator)` selects `u64`. Each channel grants
one sender and one receiver. The endpoints borrow the backing storage.
Dropping either endpoint closes it. A receiver can drain buffered messages
after sender closure. Closing the receiver abandons pending messages.

`sync.send(tx, value)` and `sync.receive(rx)` never wait for the other end.
An open channel can report `Full` or `Empty`, respectively. Concurrent use
of the same end can report `Busy`. Avoid spinning until another task makes
progress, since that task may run later on the same thread.
See [bounded channels](docs/reference/sync.md) for all outcomes and lifetimes.

`sync.multi_channel(T, capacity, senders, mut allocator)` allocates one shared
scalar FIFO with one to eight producer slots. `sync.multi_sender(ch, index)`
and `sync.multi_receiver(ch)` grant a single lease per zero-based producer
index and one receiver. An invalid count or index reports `InvalidCapacity`.
A claimed index cannot be reused, even after closure. `sync.send_multi`
serializes publication using one nonblocking gate and can return `Busy`
on contention. FIFO order follows publication. Dropping a sender or calling
`sync.close_multi_sender` closes just its slot. `sync.receive_multi` reports
`Empty` on an empty open ring while any slot is unclaimed or live. After all
slots close it drains the ring before reporting `Closed`. Dropping the
receiver or calling `sync.close_multi_receiver` abandons the queue.

`sync.shared_channel(T, capacity, senders, receivers, mut allocator)`
extends the scalar FIFO to one through eight receivers. Both counts
and both zero-based indices follow the same limits and one-time claims
as `multi_channel`. `sync.shared_sender(ch, index)` returns a
`MultiSender(T)`. `sync.shared_receiver(ch, index)` returns an independent
`SharedReceiver(T)` lease. `sync.receive_shared(rx)` removes one message
in FIFO order or returns `Busy` on lease or read-gate contention, `Empty`
while empty with a potential writer, or `Closed` after draining all closed
writers or closing this lease. Dropping a receiver or calling
`sync.close_shared_receiver(rx)` retires only that index. The last receiver
closure abandons the queue. Unclaimed indices count as open.

`sync.shared_record_channel(A, B, C, D, capacity, senders, receivers, mut allocator)`
and `sync.shared_block_channel(T, width, capacity, senders, receivers, mut allocator)`
apply the same indexed leases and closure rules to records and blocks.
Senders use the corresponding multiple-producer operations.
`sync.receive_shared_record(rx)` and `sync.receive_shared_block(rx, mut values)`
hold the read gate until the complete message is copied and the head advances.
A block width mismatch returns `WrongWidth` before claiming the gate or
touching the output. Capacity counts complete messages.

`sync.multi_record_channel(A, B, C, D, capacity, senders, mut allocator)` and
`sync.multi_block_channel(T, width, capacity, senders, mut allocator)` use
the same indexed sender lifecycle, FIFO order and closure rules. Their
payload restrictions and capacity units match the corresponding single-sender
channels below. The sender holds its own lease and the shared publication
gate until all four fields or the entire block have been stored and the tail
has advanced. A contending sender returns `Busy` without publishing a prefix.
The receiver sees only complete messages.

`sync.record_channel(A, B, C, D, capacity, mut allocator)` constructs a
`sync.RecordChannel(A, B, C, D)`. Each field type independently takes one of
the scalar types accepted by `channel_of`. A `sync.Record(A, B, C, D)`
message contains `first: A`, `second: B`, `third: C` and `fourth: D`.
`sync.record_sender` and `sync.record_receiver` grant a single
`sync.RecordSender(A, B, C, D)` and `sync.RecordReceiver(A, B, C, D)`.
`sync.send_record`, `sync.receive_record`, `sync.close_record_sender` and
`sync.close_record_receiver` follow the scalar lifetime and error rules.
All four fields are published together, and a slot becomes reusable only
after the receiver reads all four. Each slot contains four naturally aligned
atomic cells in field order. The buffer reserves capacity plus one slots
using the padded slot stride. Zero or slot-count overflow fails with
`InvalidCapacity`. Byte-limit or allocation failure returns `OutOfMemory`.
Operations after construction do not allocate.

`sync.block_channel(T, width, capacity, mut allocator)` constructs a
`sync.BlockChannel(T)` for the same scalar types as `channel_of`. Each
message occupies `width` consecutive atomic cells. Zero width, zero
capacity or overflow of `(capacity + 1) * width` fails with
`InvalidCapacity`. The usual allocation byte limit applies.
`sync.block_sender` and `sync.block_receiver` grant one `sync.BlockSender(T)`
and one `sync.BlockReceiver(T)` with the scalar lifetime and closure rules.
Close explicitly with `sync.close_block_sender` or `sync.close_block_receiver`.
Both `sync.send_block(tx, input)` and `sync.receive_block(rx, mut output)`
return `sync.BlockError!void`. `BlockError` includes `sync.Error` and adds
`WrongWidth` for slices of any length other than `width`, checked before
endpoint admission. Neither operation allocates or retains a borrow.
A failed receive leaves the output untouched. The sender publishes one
complete block at a time. The receiver advances the head only after
copying the entire block.

## Cancellation tokens (slice C2)

- `task.Cancel` is a copyable token. `let cancel = task.cancel_token(scope)`
  at the top level of the scope's block (E309 elsewhere; E300 when the name
  is not a task scope in lexical scope) reads the scope's flag at every use,
  so a spawn passes the state current at that spawn.
- `try task.check(cancel)` is an explicit cancellation point: it fails with
  `task cancelled`, or `deadline exceeded` when a deadline set the flag.
- `task.never_cancelled()` is a token that never reads cancelled; it needs
  no scope.
- Under `fail_fast` a failed task sets the flag, so a later spawn does not
  start and a later `task.check` in the body fails with `task cancelled`
  (rule 1: the body error wins). Under `join_all` the flag stays clear.
- The token is the cancellation state, an `i64` at run time: 0 running,
  1 cancelled, 2 deadline exceeded, and from 4 up a deadline still running
  (`(deadline + 2) * 2 + clock`, deadline clamped to `[0, 2**61]` ns).
  `time.cancel_after` (below) sets the deadline states.
  `task.scope_under` is not implemented.
- A program that names no cancellation form compiles to the same C and
  Direct Wasm as before this slice.

## Clocks and deadlines

Capabilities are explicit: reading the host clock is authority, so it
descends from the `Host` token like `stdio`.

- `time.Clock` is a copyable nominal token. It is not a number, and neither is
  `time.Instant`, `time.Duration`, `task.Cancel`, `task.Executor` or `Id(T)`: a value of these types comes only from
  the functions of its own module. A literal, a cast, an operator other than `==`
  and `!=` (the two time types have more, below), an index (an `Id` indexes its `Slab`), a range bound, a literal `match`
  arm, `print` or a builtin for numbers is E103 (E249 for an `Id`), and so are the
  zeros of `buffer(T, ...)`. A constant is E708, an `atomic.AtomicCell` E760, and
  a C import or export that names one E210 or E325.
- `time.monotonic(host)` borrows the `Host` and returns the host
  monotonic clock (`clock_time_get` under `--wasi`). `time.monotonic()` without it, or a program with no
  `Host`, is E309; declare `fn main(host: Host)`.
- `time.test_clock()` needs no capability; it always reads 0.
- `time.now(clock)` is a `time.Instant`: a reading of that clock, an
  `i64` of monotonic nanoseconds at run time. Only `time.now` makes one, and
  no function reads its number, since the origin of the clock is unspecified.
- `time.since_epoch(clock)` is a `time.Duration`: the wall clock of the host,
  the span since 1970-01-01 00:00 UTC (`clock_gettime`'s realtime clock natively,
  `clock_time_get` clock 0 under `--wasi`, `env.wall_ns` otherwise). It can
  step backward when the host sets its clock; measure spans with `time.now`.
  Its seconds are `time.as_seconds`, its nanoseconds past them
  `time.as_nanos(span) - time.as_seconds(span) * 1000000000`. The test clock
  reads 0.
- `time.sleep(clock, span)` waits at least `span` (`nanosleep` natively,
  a relative `poll_oneoff` clock subscription under `--wasi`, `env.sleep_ns`
  otherwise), sleeping again when the host wakes it early; a span of zero or less returns at once,
  and the test clock never waits. A host that refuses either call traps, as
  `time.now` does.
- `time.Duration` is the span between two instants, an `i64` of nanoseconds
  at run time. `time.from_nanos(n)`, `time.from_millis(n)` and
  `time.from_seconds(n)` make one from an `i64`; `time.as_nanos(span)`,
  `time.as_millis(span)` and `time.as_seconds(span)` read it as `i64`,
  truncated toward zero. A span may be negative.
- The two types have these operators and no others (E103): `Instant - Instant`
  is a `Duration`; `Instant + Duration`, `Duration + Instant` and
  `Instant - Duration` are an `Instant`; `Duration + Duration` and
  `Duration - Duration` are a `Duration`; `Duration * n`, `n * Duration`
  and `Duration / n` with an `i64` `n` are a `Duration` (the division
  truncates toward zero and traps on zero; there is no `%`, and a span does
  not divide a span); `==`, `!=`, `<`, `<=`, `>` and
  `>=` compare two values of one type. Compound assignment follows them: `+=` and
  `-=` take a `Duration` on an `Instant` or a `Duration`, `*=` and `/=` an
  `i64` on a `Duration`. A number is neither: `span + 5` is E103. The arithmetic is the checked
  `i64` arithmetic, so a result past the range traps, also in
  `time.from_millis` and `time.from_seconds`.
- `time.cancel_after(scope, clock, span)` takes a `time.Duration` and is a statement at the top level of
  that scope's block (E309 elsewhere, including a nested block; E300 when
  the name is not a task scope in lexical scope). A scope takes one
  deadline: a second `time.cancel_after` on it is E309. Once
  `now >= start + span`, a later spawn fails with `deadline exceeded`
  without running and its tokens read the deadline state.
- A token taken before the deadline passed carries the deadline, so
  `task.check` inside a task already running reads that clock and fails
  with `deadline exceeded` once it is past. A token without a deadline
  returns before any clock read, and a program with no
  `time.cancel_after` keeps the check that only tests the state.
- On native Linux, `io.read_cancellable` on standard input and
  `fs.read_cancellable` on an open file also honor a live monotonic token
  while waiting for an exclusively read pipe or FIFO. No extra build flag
  is needed. The caller must exclude competing readers through all handles.
  Expiry before reading reports `DeadlineExceeded` without changing the
  destination. Readiness does not interrupt an ongoing system call.
  Regular files and terminals may still block past the deadline.
- The Linux interpreter supports the same exclusive pipe and FIFO waits
  for `fs.read_cancellable` and, with live standard input in `crank run`,
  for `io.read_cancellable`. JSON mode and embedded input callbacks check
  the token before dispatch. A deadline cannot interrupt retries inside
  Python.
- In the interpreter, `fs.read_cancellable` and `fs.read_at_cancellable`
  check the live monotonic deadline before every read attempt, including
  retries after a reported interruption. Expiry before a read leaves the
  destination unchanged. A completed read keeps its result. The deadline
  cannot interrupt a blocking syscall.
- On hosted native Linux, ordinary `fs.read_cancellable` on a regular
  file and `fs.read_at_cancellable` recheck a live deadline before each
  read attempt, including retries after interruption. Positioned reads
  retry at the original offset. A completed read keeps its result. The
  deadline cannot interrupt a blocked call.
  An active task file slot retains its own wake and deadline protocol.
- On Linux 5.11 or later with supporting host APIs and filesystems, the
  interpreter and hosted native runtime can also retry a nonempty regular
  file read after a cache miss. Each attempt checks the original live
  deadline. Sequential reads let the kernel advance the cursor by the
  bytes read. Positioned reads preserve the cursor. A short read or EOF
  completes the operation. Read-ahead is advisory. Metadata queries,
  advisory calls and ordinary reads on fallback can outlast the deadline.
- On native Linux, `fs.write_cancellable` checks a live monotonic token
  before each write attempt. Expiry before a retry after an interrupted
  or short write reports `DeadlineExceeded`. An accepted prefix remains
  written. The check cannot interrupt a syscall or replace the result of
  a completed write or a write failure.
- In live Linux interpreter runs, `io.write_stream_cancellable` on a
  standard output pipe or FIFO can end a wait for space at the token's
  monotonic deadline. The caller must exclude all other writers and keep
  the pipe capacity stable. The interpreter checks readiness before each
  write of at most `PIPE_BUF` bytes. A written prefix stays written on
  failure. The deadline cannot interrupt a syscall in progress. This
  wait applies to stdout in `crank run` without `--json`.
- On hosted Linux with glibc, `io.write_stream_cancellable` also honors
  live monotonic deadlines while waiting for space on an exclusive stdout
  pipe or FIFO. Keep the reader connected and the pipe capacity stable.
  Use ordinary byte stdout with no other writers through any descriptor.
  Up to `PIPE_BUF` pending bytes from earlier prints get a separate
  readiness check before flushing. Each subsequent write is bounded by
  `PIPE_BUF`. Busy streams and larger pending buffers keep ordinary stdio
  behavior and can block. An accepted prefix stays written. The deadline
  cannot interrupt a syscall or limit a later flush at process exit.
- With `crank build --target native --file-read-deadlines` on hosted
  Linux and macOS, a monotonic scope deadline can also end a wait for
  input on an exclusively read FIFO. The caller must exclude competing
  readers, including through other handles. The eligible scope sets
  `time.cancel_after` and spawns one implicitly joined task whose entire
  body forwards `fs.read` or `fs.read_at` with `return try`. Both file and
  destination are simple mutable loans. For a positioned read, pass a
  `u64` literal or simple name as the third argument and forward it unchanged
  by value. A positioned read preserves the cursor and requires a regular
  file. A positioned FIFO read fails with `ReadFailed` without waiting for
  data. The read runs on the caller. Expiry before
  reading propagates `task.Error.DeadlineExceeded` at the join and leaves
  the destination untouched. The flag cannot interrupt a syscall already
  in progress or bound an open. Other reads keep their usual behavior.
  The build requires an eligible scope and rejects `--memory-limit` or
  `--emit c`.
- Combining `--file-read-deadlines` with `--parallel-file-reads --threads N`
  requires at least one eligible deadline group. Such a group uses
  `task.parallel(host)`, `join_all`, one `time.cancel_after` and two to eight
  implicitly joined spawns of the forwarding form above. A group can mix
  cursor and positioned reads. Each captured position must be independent
  of all the group's mutable loans. Each forwarding
  function returns an error union including both `task.Error` and `fs.Error`.
  The usual independent loan, stability and held-file checks apply. Every
  spawn captures its expiry gate before dispatch. The reads share one
  absolute deadline, including on caller fallback for FIFOs or aliases.
  Expiry observed before or during identity checks stops the group before
  dispatch. A previously expired gate keeps its deadline error and a read
  denied by its capability keeps its permission error. After dispatch each
  read checks independently. Completed bytes and cursor movements survive
  expiry. Every result is ready before implicit joins in spawn order.
  Eligible single reads and ordinary guarded groups remain enabled.
  See [file read deadlines](docs/design/threads-and-task-io.md#file-read-deadlines).
- The native clock is `CLOCK_MONOTONIC` on Linux, macOS, FreeBSD,
  OpenBSD and NetBSD and `QueryPerformanceCounter` on Windows; Wasm
  imports `env.monotonic_ns`.
- `time` is a compiler-known name here until `core:time` exists as a
  module (collection roots).

## Static traits

`trait Name { fn m(self: ref Self, ...) -> R }` declares method signatures; the
first parameter of every method is `Self` in one of the existing modes (`ref`,
`mut`, by value). `impl Name for Type { ... }` provides exactly those methods
for a named record, enum or built-in type, with `Self` or the type spelled out.
`trait` and `impl` are keywords. A trait method is called through its trait:
`Name.m(x, y)` resolves on the static type of `x` for a concrete receiver.
A [borrowed trait view](#borrowed-trait-parameters) instead selects the
implementation from its receiver at runtime. There is no `x.m(y)` trait
call form (E228, which names the qualified spelling), and an ordinary function `f`
is called as `f(x, y)`: `x.f(y)` is E295.

A `where` entry `T: A + B` bounds a compile-time type parameter; other entries
stay affine constraints. Inside the function a bounded `T` has only the methods
of its bounds: arithmetic and ordering on it are rejected at the definition.
A call must prove each bound, by an impl for a concrete argument or by the
caller's own bound for a symbolic one.

A generic impl declares its type parameters as a function does:
`impl(comptime T: Type) Equal for Wrapper(T) where T: Equal { ... }`. Its head is one
type constructor (a generic record or enum, or `Buffer`) applied to each impl
parameter once, so two impls never overlap and lookup needs no solver. Each
method is a generic function over the impl parameters, specialised per use like
any other, and an unused impl or bounded function emits no code. A type
implements the trait only when the impl's own bounds hold for its arguments.

A receiver of type `ref T`, such as the parameter of a closure, calls the method
of `T`.

Dispatch on a concrete receiver or bounded parameter is static. Each impl
method is an ordinary function named `Trait__Type__method`. The compiler
rewrites a static call to a direct call before IR emission, specialising
bounded calls with their generic function.

Traits are module symbols: `pub trait` makes one importable, and a trait is
identified by its declaration, not its spelling, so two modules may each declare
a trait of the same name. An impl, a bound or a supertrait names a trait that its
module declares or selects, or one through its module's namespace:
`where T: parse.Parse`, `impl shapes.Area for Square` (E220 for an unknown
trait, E204 for one that is not exported). An impl is checked against that
trait's resolved signature. A method is callable where its trait is in scope:
declared, imported or named through its namespace by the calling module.
For example, `sort.Ordered.less(a, b)` needs only the namespace import and
an applicable impl. The caller need not also declare an impl or bound on the
trait. Impls themselves are global and are never imported.

Coherence: a program has at most one impl per `(trait, type)`, both resolved to
their declarations (E226). Orphan rule: an impl lives in the module that
declares the trait or the module that declares the type (E227). Built-in types
count as declared by the language, so only a trait's own module implements it
for them. Since imports are acyclic, the orphan rule leaves no way for two
modules to implement one trait for one type; the program-wide E226 check
remains as a backstop.

Diagnostics: E220 malformed trait, impl or bound, or unknown trait; E221 impl
method differs from the trait signature; E222 missing or extra impl method;
E223 type does not implement the trait; E225 operation not provided by the
bounds; E226 conflicting impls; E227 orphan impl; E228 `value.method()` used
for a trait method; E237 a field of an impl from fields has no `Equal`. E224 (ambiguous method) is retired: a qualified call names
its trait. Messages spell traits and types as the source does, never by their
module-qualified or instance names.

A trait function without a `Self` receiver is an associated function. It is
called with its type as the first operand: `Default.make(Id)`, or
`Default.make(T)` for a `T` bounded by the trait (E231 when the type is left
out, E223 when the type has no impl). An associated function can also declare
its own compile-time type parameters. A call must prove their trait bounds
(E223). Both the default body and each implementation inherit those bounds.
An implementation may repeat them but cannot require stronger bounds (E221).

A trait method with a body is a default: an impl may leave it out or provide
its own. The body is checked once, at the trait, against `Self: Trait`, so it
uses only the trait's own methods and those of its supertraits. A default is a
generic function over `Self`, specialised for each type that calls it and
absent from the program otherwise. An impl still provides every method without
a default (E222), and an impl of a trait whose methods all have defaults, or
that has none, is written `impl Marker for Id { }`.

`trait Ordered: Equal + Hash { ... }` names supertraits. A bound `T: Ordered` implies
`T: Equal`: the methods of `Equal` are callable on `T` and `T` proves an `Equal` bound.
`impl Ordered for X` requires an impl of each supertrait for `X` (E229); a generic
impl requires one for its type constructor, and each use proves the supertrait
for its own type arguments (E223). A trait may not be its own supertrait,
directly or through others (E230).

A trait body may declare associated types: `type Item`. The name stands for
one type per impl in that trait's signatures; the impl fixes it by the type it
writes there, and two uses that differ are E221.

`for item in PLACE` over a type that implements `Iterable` of `base:iter`
(`start`, `has_item`, `item`, `advance` over an explicit cursor value) is
rewritten to a `while` loop of qualified trait calls before IR emission.
`PLACE` is a name or field path (E390 for a temporary, E391 for `for mut`), and
its root binding can be read but not changed or moved inside the body (E112).
An item typed `ref T` is a scoped alias into the collection. A type without an
impl is E223. `for mut item in PLACE` uses `MutableIterable` of `base:iter`, whose `item`
returns `mut Item`. A module needs no import to loop over a type that has the impl. A
trait of the program named `Iterable` or `MutableIterable` is an ordinary trait, and no
loop uses it. `base:iter` also implements `Iterable`
for `Buffer(T)` so a buffer satisfies `T: Iterable`; `core.map` implements both
(`for mut` yields each value, never a key).

A function bounded by `where T: Iterable` may name the trait's associated types as
`T.Item`; each instance binds them from the impl for its `T`. A name the bounds
do not declare is E392. See docs/reference/iteration.md.

A named non-generic record or enum can also name an associated type as
`Source.Item` in annotations and explicit type arguments of generic
functions. Exactly one trait in scope must fix this name for `Source`
through a written impl method without method-level compile-time parameters.
Both declarations can be selected imports. Missing or ambiguous bindings
are E392 even if two traits give the same type. A binding that requires
another unresolved projection is also E392. Storage and ownership checks
apply to the resolved type.

One equality: `a == b` on a record or enum calls its `Equal` impl and `a != b`
is the negation; a type without one is E223 (`impl Equal for T from fields`
fixes it). A derived impl compares each part with `==`, so a part whose type has
a written `equal` is compared with that method. Without such a part, at any
depth, it compiles to the built-in structural comparison, and its operands need
no place. Scalars, text, fixed arrays, slices and instances of generic data such
as `Option(i32)` keep the built-in `==`: it compares their elements and payloads
structurally, also inside a derived impl, and calls no written `equal`.

`Equal` (`base:equal`, `trait Equal { fn equal(self: ref Self, other: ref Self) -> bool }`)
needs no import: like `Host` and `stdio`, every module outside `core` sees it
unless it declares or imports its own `Equal`. Such an own trait is an ordinary one:
`==` and `from fields` never use it (E223, E220).

Impls from fields: `impl Equal for Point from fields` makes the compiler write
`equal(self: ref Point, other: ref Point) -> bool` for a non-generic record or
enum declared in the same module. A record compares every field in declaration
order; an enum compares the variant, then its payload. `from` and `fields` are
contextual words. A field or payload whose type is declared in the module without
an `Equal` impl is E237, naming the field. The generated impl is an ordinary
impl: E226 and E227 apply.

After importing `core:sort`, `impl sort.Ordered for T from fields` generates
`less(self: ref T, other: ref T) -> bool` for a non-generic record or enum
declared in this module. T must also implement `Equal` (E229). Each field
and positional payload must satisfy `Ordered`, including generic bounds
(E223). Records compare fields in declaration order. The first field for
which `less` succeeds in either direction decides the order. Ties advance
to the next field. An empty record or a complete tie returns false.
Enums compare variants in declaration order and then the active payload,
comparing named fields as for records. E226 and E227 apply. Only `Equal`,
`Hash`, `Ordered` and `format.Describe` support `from fields` (E220 for another trait,
and for a distinct type, which has no fields).

Generic records and enums declared in this module can derive `Equal`.
For example, `impl(comptime K: Type) Equal for Row(K) where K: Equal from fields`
compares the active variant and its fields in declaration order. For a type
parameter or generic application it calls `Equal.equal`. The bounds must
supply this method even for an unused impl (E223). A local concrete type
missing `Equal` gives E237. Fixed fields and sequences keep their ordinary
comparisons. A built-in scalar comparison alone does not supply an `Equal`
impl. Call `Equal.equal` or a bounded helper to use the generated method.
As with handwritten impls, `==` and `!=` on generic data remain structural.

A generic record or enum can also derive `Ordered`, as in
`impl(comptime K: Type) sort.Ordered for Row(K) where K: sort.Ordered from fields`.
The usual generic impl head and coherence rules apply. Bounds precede
`from fields` and must establish `Ordered` for every field and positional
payload even when the impl is unused (E223). The type must implement the
standard `Equal` trait for every type argument covered by the ordering.
After matching the two impl heads, the ordering bounds must imply the
equality bounds (E229). Calls specialize the generated method like any
other generic impl.

For a declared or imported trait named `Hash` with
`fn hash(self: ref Self) -> u64`, `impl Hash for T from fields` generates
a shared method for a record or enum declared in this module.
T must implement `Equal` (E229). Each field and positional payload must
implement `Hash` (E223). Generic records and enums follow the same
bound and coherence rules as derived ordering.

The [derived hash](docs/reference/derived-hash.md) starts at
`14695981039346656037`. Each word updates the accumulator with
`int.wrapping_mul(accumulator ^ word, 1099511628211)`. Records contribute
one hash per field in declaration order. Enums contribute the zero-based
variant index, followed by the active positional payload hash or one hash
per named payload field in declaration order. This mix is unkeyed. Authors
of custom implementations must ensure that equal values have equal hashes.

After importing `core:format`, `impl format.Describe for T from fields`
generates `describe(self: ref Self, out: mut format.Writer) -> format.Error!void`
for a local record or non-generic enum. A generic record may use a bounded
generic impl. Each field or positional payload must implement
`format.Describe` (E223). No `Equal` impl is required. The method borrows
each field in declaration order, including private fields, or only the
active enum payload. It writes the type name and labeled fields or the
qualified variant, propagating each error immediately. Earlier writes remain
in the caller's scratch. See [derived descriptions](docs/reference/derived-describe.md)
for the forms and string escapes.

Trait parameters and projections from generic applications, primitive types
and module-qualified owners remain open.

## Borrowed trait parameters

A function may take a shared `ref dyn Shape` or exclusive `mut dyn Shape`
parameter. The trait must be known at declaration time. An ordinary
function can be generic over other types. Write `dyn(Shape, ref c)` or
`dyn(Shape, mut c)` for a named plain record or a stable field of a plain
record. A field projection retains the enclosing record's loan. Shared
dispatch may also borrow a named storable owning record without views or
capabilities. Its owner retains responsibility for cleanup. A move before
the last use of the shared view is rejected. The
concrete type must implement the trait and all supertraits (E223).
A mutable view needs writable storage (E110) and exclusive access (E172).

Forward a shared view `s` as `consume(s)` and an exclusive one as
`consume(mut s)`. A shared view or shared field can also supply a declared
supertrait parameter. The conversion preserves the receiver and selects
slots by declaring trait, including in a diamond hierarchy. There is no
downcast or conversion to an unrelated trait. Qualify each method with its
declaring trait, including inherited methods. Write `Shape.area(s)` for a
`ref Self` receiver and `Shape.resize(mut s, size)` for a `mut Self`
receiver. Only a mutable view permits the latter (E228). A shared view
requires that all methods, including inherited ones, use `ref Self`.

A call may borrow several receivers. Every exclusive loan must be
independent of all the others, including through aliases and forwarded
views. Repeating an exclusive receiver is E171. Overlap found through
the backing storage is E172.

Other arguments in a call creating a shared view must be names or literals.
For a `ref fn` parameter, a callback literal may capture by `copy` or `ref`.
A mutable capture is rejected (E171). These restrictions apply in either
argument order, before implicit conversions and constant folding.
When creating or forwarding an exclusive view, arguments besides the
trait views must be by-value scalars or named plain records with the same
field restrictions as method arguments below. A record argument cannot read the exclusive
receiver (E171) or overlap its loan through an alias (E172). A separate
copy bound before the call is allowed. A method call through an exclusive
view also accepts named records. Scalar arguments may use names, literals,
unary negation and binary `+`, `-`, `*`, `/` and `%` (E171 for other forms).
Ordinary typing and loan rules still apply. In particular a scalar name
cannot read through a live alias of the exclusively borrowed record (E172).

The trait must have at least one method. Each method takes `ref Self` or
`mut Self`. Additional arguments are by-value integers, floats, booleans
and nonempty plain records, including concrete generic specializations.
A method may also accept a read-only slice of plain scalar elements.
A slice argument retains its backing loan for the call. A record field
must be public and contain a scalar or another such record. The caller evaluates each argument
once in source order. The slot takes its scalar leaves in depth-first
declaration order, including each occurrence of a repeated record type.
A method taking or returning records may have at most 998
scalar arguments after expansion, excluding the receiver (E228). This
reserves two Wasm parameters for the receiver and a possible result address.
The result may be a scalar, `void` or a nonempty plain record with
public fields following the same nesting rules as arguments. The record
is an independent copy. No field may contain a view or owner. Any of these
results may be wrapped in one or more typed error results. Each layer retains its declared error
type.

A method taking `ref Self` may lend a `ref T` or `[]T` for scalar `T`.
The receiver must be the sole lender, so the method cannot take a slice
argument. The receiver's backing storage stays borrowed through the last
use of the result, even if the view itself has no further uses.

On a shared view, one typed error layer may wrap the loan. A helper taking
a shared trait view may return the loan to its own caller. The loan stays
tied to the original receiver across each such call. On an exclusive
view, the method must return the loan directly. The loan stays local to
the borrowing function and suspends mutation and exclusive forwarding
of the view through the loan's last use.

A capability requirement, another occurrence of `Self`, an associated
type in the signature or a compile-time argument rules out the method
(E228). Each slot selects the same implementation as a direct call on the
concrete receiver. A matching override takes precedence over a default
body, including for inherited methods. A generic implementation is
specialized for the concrete receiver.

Declare a shared local with `let s: ref dyn Shape = dyn(Shape, ref c)`.
The annotation is required. The initializer may also be a matching shared
view, a shared trait field of a named record or a function returning a
shared view. Every copy retains the backing loan. A write to the receiver
before the last use of any copy, including a deferred use, is E172.
For each exit, deferred uses count in the order the deferred statements
run. A deferred write can follow the final deferred read if no other live
loan prevents the write. A returned reference remains live during cleanup.
A local declared with `let s: mut dyn Shape = dyn(Shape, mut c)` holds
an exclusive loan of the writable record through the last use of `s`,
including deferred uses. Until then, access to the record must go through
`s` (E172). The binding itself stays immutable. An exclusive descriptor
cannot be copied. Local trait views cannot be captured or sent to tasks.

Ordinary and generic records may declare trait fields. Initialize a shared
field with a constructor such as `Slot { item: dyn(Read, ref counter) }`.
A record containing shared views follows stored-view rules. Its copies
retain the loans (E715). It may be returned when backed by the caller's
shared storage. A local or by-value lender cannot escape (E713). A record
with a `mut dyn` field must be constructed directly in an immutable local.
It cannot be copied, returned, captured or sent to a task. Call through
the field or forward it explicitly with `mut`.

A function returning `ref dyn Shape` may choose among shared parameters
of concrete types or matching shared trait views. Return the view parameter
itself or construct a view of the shared parameter or its plain field.
All candidate loans stay live through the last result use, even when a
branch selects just one. An exclusive result requires exactly one mutable
lender, a concrete record or matching exclusive view. Both forms allow
scalar inputs. A local or shadowing binding cannot supply the returned
loan (E713). Bind the result to an annotated immutable local. Lenders
must be stable named places. A temporary or nested result call cannot
back the returned loan (E171). A returned exclusive reborrow suspends
its parent until the child's final use, including any deferred use.

A view contains two words. The first is the borrowed
address. For a single method the second word is its typed function reference.
For multiple methods it points to a shared read-only table of typed function
references for the trait and concrete record. A table lists supertraits
recursively in source order before the trait's own methods in declaration
order. A common ancestor contributes its methods only on its first visit.
Constructing the view needs no allocator. See
[borrowed dispatch](docs/reference/borrowed-dispatch.md).
