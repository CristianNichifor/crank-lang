# Typed errors

Status: partly built.

- Built: error enums, `E!T`, `include`, `catch |e|` and `match` (#145 to #182, SPEC.md "Typed
  errors"), and since #331 [errors that carry data](error-data-design.md).
- Not built: `via` (4.5 c, slice T5).

Written 2026-12-10 against `origin/dev` at 3db5a65; section 2 describes the language of that date.
Costs not marked as shipped are **estimates**.

**The string error `!T` is removed** (owner, 2026-12-13; replaces TE-5). Every
fallible function names its error enum, so a caller can tell errors apart, an
error crosses C as a code, and the migration bridge of section 10 has no use.
Where the text below keeps `!T`, it records the first design.

Resolves D3-1 and cross-check item 11 of docs/design/design-order.md
(`docs/design-order`): one error design shared by the standard library
(D3), component interop (D5) and the package resolver (D6).

## 1. Why now

The owner's one failure rule makes every fallible operation a `try` at
the line where it can fail; sticky and deferred failure are dropped. Errors
are then on every allocation, read and parse path, so what an error *is*
decides both the cost of those paths and whether a caller can react to a
failure other than by printing it.

## 2. Errors on 2026-12-10

- `!T` is "a T or an immutable UTF-8 string"
  ([SPEC: Errors, capabilities, and allocation](../../SPEC.md#errors-capabilities-and-allocation)).
  `fail("reason")` builds one, `try` propagates, `catch` takes a lazy
  fallback. An ignored error union is E151.
- Layout (`crank_lang/backends/shared/backend_layouts.py`, `ty.name == 'error'`):
  `{ failed: int, error: str, value: T }`. The `str` is a pointer and a
  64-bit length, so the error half is larger than most payloads.
- Internal return ABI for scalar payloads:
  - native: `uni_ires { value, failed }` in two registers; the message
    travels through the side slot `uni_ires_error`, written only on
    failure (`runtime/c/c_runtime.h`).
  - Clang Wasm on `dev`: the result struct through memory. On
    `perf/error-result-return` (6862bc3): one i64; a payload of at most
    32 bits carries the failure flag in bit 32, a wider one raises
    `uni_ires_failed`, which the caller clears.
  - Direct Wasm (`crank_lang/backends/direct_wasm/wasm_abi.py`): an i32 failed flag; the payload in a
    result global, the message pointer and length in two failure globals.
- The only way to tell errors apart is string equality (`uni_str_eq` on
  the two messages). `catch` cannot see which error it caught.
- Inventory, measured in this worktree:

  | What | Count | Command |
  | --- | ---: | --- |
  | `fail("...")` sites in Crank sources | 153 | `grep -rhoE 'fail\("[^"]+"\)' core examples benchmarks selfhost applications \| wc -l` |
  | distinct messages among them | 47 | same, `\| sort -u \| wc -l` |
  | distinct messages in `core/` | 8 | same over `core` only |
  | runtime message literals in `*.py *.h` | 80 | `grep -ohE` for the six strings below, `\| sort \| uniq -c` |

  The six runtime messages and their literal counts: `allocation failed`
  51, `input read failed` 7, `invalid arena size` 7, `buffer full` 6,
  `output write failed` 5, `buffer empty` 4. `buffer full` has had no
  producer since `buffer.push` grows a full buffer. `feat/host-io` adds
  `stream is not readable` and its siblings; D3 plans a string table
  mapped from errno. No `.crk` file uses `error` as an identifier
  (`grep -rnE "\berror\b" --include=*.crk .` outside string literals: 0).

So the set of errors is already small and static. The strings are names
written as prose.

## 3. Requirements

1. A caller can branch on the kind of error, checked for exhaustiveness.
2. No allocation, hidden or otherwise, to create, propagate, convert or
   describe an error.
3. Conversion between error types is written in source. No trait lookup,
   no inferred sets, no universal error type.
4. The success path of `try` costs no more than today. The failure path
   costs no more than today.
5. A program that declares no error enum compiles to the same code as
   today on all four backends.
6. Existing `!T` code keeps compiling during migration, with the same
   output.

## 4. Design

### 4.1 Error enums

```text
pub error Error {
    NotFound         = "file not found",
    PermissionDenied = "permission denied",
    IsDirectory,
}
```

- `error Name { ... }` declares a nominal **error enum**: an enum whose
  variants are all payload-free. It follows the enum rules already in
  SPEC.md: constructors are `Name.Variant`, patterns are
  `Name.Variant`, `match` is exhaustive with no wildcard arm, values copy
  and compare with `==`.
- A variant may carry a **static message**, a string literal. Without one
  the message is the variant's qualified name (`fs.Error.IsDirectory`).
- Private by default; `export` as for any declaration. With qualified
  imports the convention is one enum named `Error` per module, read as
  `fs.Error`, `text.Error`. A module may declare more.
- Limits: 1 to 65535 variants (E310).
- `error` becomes a reserved word.

### 4.2 Typed error unions

```text
fn open(path: []u8, host: fs.Host) -> fs.Error!File
```

- `E!T` is "a T or an E". E must be an error enum (E313).
- The enum is always written: the untyped form `!T` is E316.
- In a function returning `E!T`, `fail` takes a value of E:
  `fail fs.Error.NotFound`. A string there is E316.
- A success value converts implicitly, and unions may nest.

### 4.3 Propagation: `try` needs the same type

`try f()` is accepted when the error type of `f` **is** the error type of
the enclosing function, or is included in it (4.5). Anything else is E311.
There is no implicit widening, no conversion trait, and no type that every
error converts to.

### 4.4 Handling: `catch` with a binding

`expr catch fallback` is unchanged and works for `E!T`. One form is added:

```text
let file = fs.open(path, host) catch |e| {
    match e {
        fs.Error.NotFound         { return default_config() }
        fs.Error.PermissionDenied { fail config.Error.Unreadable }
        fs.Error.IsDirectory      { fail config.Error.Unreadable }
    }
}
let size = parse_size(text) catch |e| size_fallback(e)
```

- `|e|` binds the error as a plain value of type E, immutable, scoped to
  the handler.
- After the binding, a `{` starts a statement block that must not fall
  through (return, `break`, `continue`; E314 otherwise), unless the catch
  is a whole statement whose success is void. Anything else
  is a fallback expression, evaluated only on failure as today.
- Matching on the kind is the ordinary `match` statement. Exhaustiveness
  (E192) is what tells a caller that a library added a failure.
- `|` cannot begin an expression, so the form is unambiguous after
  `catch`. The spelling follows Zig.

### 4.5 Conversion at module boundaries

Three ways, all visible in source, in order of preference.

**(a) Inclusion, declared in the enum.**

```text
pub error Error {
    include mem.Error,
    include fs.Error,
    BadHeader = "bad header",
}
```

`include X` copies the variants of error enum X into this enum under the
same names, as one contiguous block. `try` of an `X!U` is then accepted in
a function returning this enum, and `match` arms may name the included
variants as `config.Error.NotFound`. The conversion is a fixed offset
added to the code on the failure path; no user code runs. An
enum that arrives twice is there once, at its first place; its copy takes a
comparison more on the failure path. Name clashes between
different enums, cycles and non-error operands are E310. Inclusion is one
way: getting an `fs.Error` back out of a `config.Error` takes a `match`.

This covers the common case, allocation failure, without a conversion at
every allocating call. It is the one place where `try` changes an error's
type, and the permission is written once, in the declaration of the
receiving type (decision TE-2).

**(b) A named conversion function with `via`.**

```text
fn from_fs(e: fs.Error) -> config.Error { match e { ... } }

let file = try fs.open(path, host) via from_fs
```

`try x via g` is defined as `x catch |e| { fail g(e) }`. `g` must
name a function `fn(E1) -> E2` that is infallible and has no `using`
clause (E315). It is a direct call: no function values are needed.

**(c) The long form**, `catch |e| { ... fail ... }`, when the
mapping depends on local state.

### 4.6 Context without allocation

An error is a code. Three sources of context, none of which allocate:

1. **Static message.** `error_message(e) -> str` returns the variant's
   literal; `error_name(e) -> str` returns its qualified name. Both index
   a constant table, emitted per error enum and only if some reachable
   call or an error-returning `main` needs it.
2. **A caller-provided detail record.** Position, offending byte, path or
   errno go in a record the caller owns and passes `mut`:

   ```text
   pub type ParseDetail { offset: usize, line: u32, found: u8 }
   export fn parse(src: []u8, detail: mut ParseDetail) -> Error!Ast
   ```

   The callee writes it before `fail`. A caller that does not care
   passes a scratch record and pays one or two stores on the failure path
   only. This is the diagnostics-parameter pattern of Zig's standard
   library, and the capability-as-argument rule applied to error context.
3. **A caller-provided buffer** for formatted text: a function
   `describe(e, detail, out: mut Buffer(u8)) -> mem.Error!void` in the
   module that owns the enum. Formatting is a library call the caller
   chooses to make, into storage the caller chose.

Not provided: wrapped error chains, backtraces, payload-carrying variants
(decision TE-3). A cause can be kept by storing the inner code in the
detail record.

### 4.7 `main`, tests, printing

`main` may return `E!void` or `E!i32`. An unhandled error writes
`error_message(e)` and a newline and exits 1, as today. `print` still
rejects error unions (E193); print a caught error with
`print(error_message(e))`.

## 5. Representation and ABI

An error enum value is a `u32` **code**: 0 is "no error", variants are
numbered from 1 in declaration order, included blocks first, in order.
Codes are local to the enum, so adding a variant to one module renumbers
nothing in another, and semantic identities stay stable for incremental
reuse. (Zig numbers errors across the whole program instead.)

Stored layout of `E!T`, all backends: `{ code: u32, value: T }`; failure
is `code != 0`. The separate `failed` field and the 12 or 16 byte `str`
are gone.

| Backend | Internal return of `E!T`, scalar T | Aggregate T, exports, `main`, tests |
| --- | --- | --- |
| Interpreter | a success value or an (enum, ordinal) pair | same |
| Native (C/Clang) | `uni_ires { value, failed }` in two registers, with `failed` holding the code. `uni_ires_error` is neither written nor read | hidden output pointer to the stored layout |
| Clang Wasm | one i64, building on 6862bc3. T of at most 32 bits: value in bits 0-31, code in bits 32-63, where 6862bc3 puts its flag in bit 32. Wider T: value in the i64, code in `uni_ires_failed` (u32), cleared by the caller as now | hidden output pointer |
| Direct Wasm | the i32 result is the code instead of the flag; payload in the result global as now; the two failure globals are not touched | hidden output pointer |

Expected cost against `!T` (**estimates**, to be measured in T2):

- Success path: the same instructions. The test of the flag becomes a test
  of the code, which is the same word.
- Failure path: fewer. No message pointer and length are stored by `fail`
  or reloaded by `try`; propagation to the same type is a branch and a
  return, to an including type one extra add.
- `==` on two results compares integers instead of calling `uni_str_eq`.
- Storage: `E!i32` would take 8 bytes. `!i32` takes 32 on wasm32 and
  32 on native64 today, measured with
  `BackendLayouts({}).layout(Ty('error', Ty('i32')), target).size`.

Shipped in the C backend: the return of `E!void` and of `E!T` with T of at
most 32 bits. A wider scalar is still returned as a struct, natively and in
Clang Wasm. The small struct was the slow case: natively code and value shared
one register, a shift at every return and call.

### 5.1 Why "error or id" cost more than C

`build` in binary-trees returns `Error!Id(Node)` and calls itself twice. C
returns a plain id. Measured on 2026-12-14 with Clang 22 on the laptop (Intel),
large input, medians of 30 paired runs:

| Native build | Instructions | Cycles against C |
| --- | --- | --- |
| C port | 1,126 M | 1.00 |
| before | 1,342 M | 1.08 |
| error exits joined | 1,176 M | 0.96 |

Two other ways to return the pair do not help: the code in the high half of one
register needs the same number of instructions (+0.00%), and a negative number
for an error needs 5.6 to 6.8% more. A test of the code is one fused instruction
pair and is not the main cost.

The main cost was in the leaves. Clang saves registers only around the part of a
function that needs them if a single block ends that part. Each `try` in the
`if` returned straight to the function's end, which the leaf also reaches, so
the leaf saved and restored four registers as well. Two steps in the C backend
repair this; every check stays:

1. If a function ends in an `if` without `else` and a `return` of a name or a
   literal, and the `if` body has a `try` of a program function, all exits from
   that body go through one label, after their own cleanup. An empty `asm` keeps
   the block apart.
2. Such an error exit passes the value on instead of clearing it, and
   `UNI_CUNPACK` states the range of both registers. Without this step Clang
   moves the success path out of line: 10% fewer instructions than before, but
   8% more cycles.

Wasm has no registers to save, and the joined exit cost binary-trees 2.1% there.
The C for Wasm therefore keeps its plain returns.

Not covered: an `if` with `else`, a `match` as the last statement, and a
function that returns no error.

Boundaries:

- **Component Model (D5).** An error enum is a WIT `enum`; `E!T` is
  `result<T, E>` with no `Result(T, E)` type invented for it.
- **C (D5).** A C export returns an error enum as a code and writes the value
  through a pointer (SPEC.md, "C exports").
- **Host table (D3.2).** The errno and WASI table generates one error
  enum with messages instead of a string table. The D6 resolver matches
  `fs.Error.NotFound`, not the text `not found`.

## 6. Zero cost when unused

- No error enum declared: no new type, table, global or instruction. Exit
  criterion of every slice: count delta 0 on existing benchmarks.
- Message and name tables: emitted per enum, only when referenced.
- Detail records and `describe`: ordinary code, paid for by callers that
  use them.
- No runtime registry of error types, no type ids, no unwinding tables.

## 7. Diagnostics

Block **E310-E319** and **W310-W319**. In the registry of docs/design/design-order.md
E300-E309 is the last assigned block before E800, and no `origin/docs/*`,
`origin/design/*` or `origin/feat/*` branch (64 checked) mentions E310-E399
(`git grep -ohE "\bE3[1-9][0-9]\b" <branch> -- docs '*.md'`: no match).
The registry row is still to be added on `docs/design-order`.

| Code | Meaning |
| --- | --- |
| E310 | Malformed error enum: a field that an error cannot carry, more than 8 bytes in one variant, no variants, more than 65535, duplicate variant or message, `include` of a non-error type, include cycle, name clash between blocks |
| E311 | `try` would change the error type. The message names both types; the hint lists `include`, `via` and `catch |e|` |
| E312 | `fail` argument is not a value of the function's error type or of an enum it includes |
| E313 | `E!T` where E is not an error enum |
| E314 | `catch |e| { ... }` block can fall through, or the binding escapes |
| E315 | `via` target is not a named infallible `fn(E1) -> E2` without `using` |
| E316 | `!T`, or `fail` with a string: an error is a value of an enum |
| W310, W311 | Not used: W311 went with the migration bridge it reported (section 10) |

E151 (unhandled error union), E192 (non-exhaustive match) and E193 keep
their meaning and apply to typed errors unchanged.

## 8. Comparison

| Language | Model | Taken | Not taken, and why |
| --- | --- | --- | --- |
| Zig | Error sets; one program-wide integer per error name; sets coerce to supersets; `!T` infers the set; `anyerror`; no payloads, so a diagnostics parameter carries detail | Integer codes, no payload, diagnostics parameter, `catch |e|`, explicit set composition (as `include`) | Program-wide numbering (codes change with unrelated modules); inferred sets and `anyerror` (the signature no longer says what fails); structural sets (two modules' `NotFound` become the same error) |
| Rust | `Result<T, E>` with any E; `?` calls `From::from`; `anyhow` boxes a `dyn Error` on the heap with a backtrace | Nominal enums per module, exhaustive `match` | Implicit `From` in `?` (conversion code runs unseen at the call); boxed errors (allocation on the failure path); payload-sized E (large results returned through memory) |
| Go | `error` interface values; sentinel values compared with `errors.Is`; `fmt.Errorf("%w")` wraps and allocates | Per-package names read as `fs.Error`; comparison with a named value | Interface boxing and wrap chains (allocation, linear `Is` walk); errors that can be dropped; no exhaustiveness |
| Swift | `throws(E)` (SE-0413) beside untyped `throws`; a typed throw converts to another type only by catching and rethrowing; Embedded Swift requires the typed form because the untyped one needs an existential box | The two-level model: `E!T` typed, `!T` untyped; exact-type propagation | The existential `any Error`; `do`/`catch` regions, which do not mark the failing line |
| Odin | Errors are ordinary last return values, usually enums or unions whose zero value is "none"; `or_return`, `or_else`; `Allocator_Error` as a shared enum | Zero is success; a shared allocation enum in the runtime collection; no conversion machinery | Multiple returns (the value is readable when the error is set); unions of enums as the composition tool (a wider tag and a payload where `include` needs neither) |

## 9. Mapping onto collections

No existing `core/*.crk` file moves. New declarations are written so they
land in these places later:

| Enum | Home | Variants (message kept equal to today's string) |
| --- | --- | --- |
| `mem.Error` | `base:mem` | shipped: `OutOfMemory = "allocation failed"` |
| `mem.PopError`, `mem.SlabError`, `mem.ArenaError` | `base:mem` | shipped: what `buffer.pop`, `slab_push` and the arena constructors fail with. An empty pop is an error of one variant, not an `Option`: section 10 gives every builtin that fails a `base:` enum |
| `host.Error` | `core:host` | shipped: `os.args` and `os.env` |
| `number.Error` | `core:number` | shipped: `Overflow`, for `int.checked_*`. `parse.Error.NumberOutOfRange` does not fit: including it would bring the causes of a bad text |
| `task.Error`, `c.Error` | known to the compiler, like `task.Policy` and `c.non_null` | shipped: `Cancelled`, `DeadlineExceeded`; `Null` |
| `io.Error` | `core:io` | `include mem.Error`, `ReadFailed = "input read failed"`, `WriteFailed = "output write failed"`, `NotReadable = "stream is not readable"`, ... |
| `fs.Error` | `core:fs` | generated from the D3.2 host table |
| `map.Error`, `text.Error`, ... | their `core:` modules | `KeyNotFound`, `DuplicateKey`, `TooLarge`, `InvalidUtf8`, ... |

`base:` enums include nothing from `core:`. `vendor:` wrappers map a C
status to their own enum inside the wrapper (D5 `!give`).

## 10. Migration of string errors

1. **Builtins first.** The builtins that fail today (`buffer`, `arena`,
   pushes, `read_all`, `write_stdout`) return the `base:` enums above.
2. **Bridge.** While migration runs, `try` of an `E!U` inside a `!T`
   function is accepted, defined as
   `catch |e| { fail error_message(e) }`, and reported as W311.
   Because the messages equal today's strings, program output and every
   differential expectation stay byte-identical. The bridge is the only
   implicit conversion in this design and is removed in T8.
3. **Library modules,** one per pull request, after the six queued
   branches land: declare `Error`, change signatures to `Error!T`, replace
   `fail("...")`. W310 counts what is left.
4. **End state.** `!T` is gone everywhere, `main`, tests and examples
   included, and so are the bridge, W310 and W311; E316 rejects the old forms. A small program
   declares its error in one line: `error Bad { Input = "bad input" }`. The
   text of an error is `error_message(e)`.

## 11. Decisions for the owner

| Id | Question | Recommendation |
| --- | --- | --- |
| TE-1 | Binding syntax | `catch |e|`, the Zig spelling. Alternative: `catch as e`, which reuses a keyword but gives `as` a second meaning |
| TE-2 | Is `include` explicit enough for "no hidden conversion"? | Yes: it is declared once in the receiving type, runs no user code and costs one add on the failure path. Without it every allocating call in every module needs `via`. If rejected, drop slice T4; nothing else depends on it |
| TE-3 | Payload-carrying variants | Not now. A 16-bit detail packed above the code would still fit the i64 return, but the detail record covers errno and positions without widening anything. Revisit with a measured consumer. **Built 2026-12-24** for named fields of plain data, at most 8 bytes: SPEC.md, "Errors that carry data" |
| TE-4 | Wildcard arm for error enums from other modules | No. A new failure in a dependency should stop the build at each `match`; `via` functions keep the arms in one place per module pair |
| TE-5 | End state of `!T` | **Decided 2026-12-13: remove it from the language** (section 10, step 4). The recommendation was to keep it outside `base:` and `core:` exports |
| TE-6 | Keep the bridge (W311) permanently | No. Remove it in T8 so that only `include` lets `try` change a type |

## 12. Slice plan

Standing exits for every slice: differential tests on all four backends;
`python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1
--max-count-increase 0` shows no count change on existing benchmarks; reject
tests for each new diagnostic.

| Slice | Scope | Measurable exit |
| --- | --- | --- |
| T1 | `error` declarations, `E!T`, typed `fail`, same-type `try`, existing `catch`; stored layout `{code, value}` through the existing output-pointer path on all backends; E310-E313 | A `typed-errors` benchmark program (a parser failing on a fixed share of inputs) with a `!T` twin, both under the count gate. Typed executes no more instructions than the twin on any backend |
| T2 | Register ABI of section 5 on native, Clang Wasm (needs 6862bc3 on `dev`) and Direct Wasm | Failure-path stores per `fail` and per propagating `try` drop to 0 for scalar T, counted with `tools/profiling/profile_error_results.py` and `tools/profiling/wasm_instruction_profile.py`; success-path counts equal the twin's |
| T3 | `catch |e|`, `match` on the code, `error_message`, `error_name`, typed `main`; E314 | Direct Wasm output of every existing example is byte-identical to the base (`cmp`); the message table appears only in programs that reference it |
| T4 | `include` and the offset on propagation (if TE-2 is accepted) | Success-path count equals a same-type `try`; failure path adds exactly one add |
| T5 | `try x via g`; E315 | Emitted Direct Wasm is byte-identical to the long form in 4.5 (c) for the test corpus |
| T6 | `base:` enums for builtins; the bridge; W310, W311 | Output of all examples and benchmarks unchanged on four backends; the word-count and config-arena counts do not rise; the W311 count is recorded as the migration baseline |
| T7 | Library modules, one pull request each | W310 and W311 fall with every pull request; counts do not rise |
| T8 | Remove the bridge; E316; D3.2 table generates `fs.Error`; D5 maps `E!T` to `result<T, enum>` | W310 = W311 = 0 in `base:` and `core:`; a component round trip of an error enum passes |

T1-T3 need no other design. T6 should follow the six queued `core`
branches. T8 is where D3.2 and D5 pick this design up.

## 13. Risks

- The estimates in section 5 are unmeasured. T1's twin benchmark is the
  check; if typed errors do not beat strings on the failure path, the ABI
  in T2 is revisited before T3.
- 6862bc3 is not on `dev`. The Clang Wasm row depends on it.
- Exhaustive `match` without a wildcard makes a new variant a breaking
  change for every consumer. That is intended (TE-4) and will be felt once
  packages exist (D6).
- The bridge makes behaviour during migration differ from the end state.
  W311 keeps every use visible.
- `error` as a keyword: no current `.crk` source uses it as an
  identifier, but the six queued branches were not checked.
