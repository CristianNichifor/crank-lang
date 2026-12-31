# Distinct types: zero-cost nominal wrappers (design)

Status: partly built.

- Built: slice 1, the operation list and privacy rules W1 and W2 of slice 2, and E405 for every
  print (#144, `crank_lang/frontend/distinct_types.py`, SPEC.md "Distinct types"). `core:path` uses
  it for `Path`.
- Not built: rules W3 to W5 beyond SPEC.md, exports (L3, E406), generic distinct types (E402 today),
  traits and forwarding impls (slice 3), printing by the declaring module (slice 4), and the use in
  `core:text` and `core:time` (slice 5).

Written 2026-12-11. Line numbers refer to branch `docs/status-2026-12-11` at 9b601f41.

Evidence labels: **cited** means a file and line in this tree; **proposal**
is this design's decision and is not in the tree; **estimate** is a target,
not a measurement; **unverified** is from memory. No benchmark was run for
this document.

This design reopens one decision. docs/status/language-gaps.md:326-332 (section
4.4) settled distinct types as "records with one private field, no new
mechanism". Section 3.15 of the same file (docs/status/language-gaps.md:224) since
raised distinct newtypes to E3 after the NemesIIS analysis, with no design.
Section 2 below shows why the record convention is neither zero-cost nor
explicit enough about who may construct a value.

## 1. Goals

| Crank goal | What it means for distinct types |
| --- | --- |
| Safety | A `UserId` is never a `u64`, a `SafePath` is never bytes, an `UntrustedText` is never text. Mixing them is a compile error, not a review comment. |
| Zero cost | Same size, alignment and calling convention as the base type on all four backends. No wrapper struct, no copy, no check. |
| One audit point | The code that may make a value is named by one declaration line, and module privacy enforces it. |
| No hidden intent in naming | Wrap and unwrap are written out at the call site and are greppable. No implicit conversion in either direction. |
| Differential parity | Interpreter, native, Clang Wasm and Direct Wasm agree, because the type is erased before IR. |
| Zero cost when unused | A program with no `distinct` declaration compiles to the same C and Wasm as before. |

Non-goals: unit-of-measure arithmetic, refinement predicates checked by the
compiler, inheritance of base-type operators, subtyping.

## 2. Today (cited)

- **Aliases are transparent.** `type Name = Existing` introduces no new type
  identity (SPEC.md:314-315). A cyclic alias is E709 (SPEC.md:315).
- **The distinct convention** is one sentence: "Distinct types stay records
  with one private field" (SPEC.md:316). A record with any private field
  can be constructed only in its defining module; outside it, field access,
  mutation and borrowing are E206, and structural equality, `assert_equal` and
  printing are rejected (SPEC.md:838-846).
- **Privacy is checked before lowering** and adds no runtime representation;
  generic functions keep their defining module's authority after
  specialization, and a type argument grants no private access
  (SPEC.md:848-851).
- **Records are aggregates at run time.** Direct Wasm passes aggregates by
  i32 address of a caller-owned snapshot and returns them through a hidden
  result pointer; only scalars keep their Wasm value representation
  (SPEC.md:974-977). A one-field record around a `u64` is therefore an
  addressed snapshot, not an `i64` local. Whether Clang scalarises the
  native C struct in every case was not measured.
- **Nominal tokens exist ad hoc.** `time.Clock` is "a copyable nominal token"
  with E103 on a cast (SPEC.md:1464). Host capability tokens are records with
  private fields (core/host.crk:8-23), unforgeable by E141 (SPEC.md:770-772).
- **Numeric conversion is explicit** (SPEC.md:68-69).
- **`keypolicy` is the one declared nominal form.** `keypolicy P(K) { hash: h,
  equal: eq }` makes `P` "a nominal type" carried in `Map(K,V,P)` and
  `Set(K,P)`; invalid pairing is E184 and forbidden policy effects are E185
  (SPEC.md:1393-1401).
- **Text** is a record with one private `Buffer(u8)` field whose constructors
  validate UTF-8 (core/text.crk:5-10). It is today's example of the
  convention and has the costs below.

Gaps of the record convention, each a reason for this design:

1. Not zero-cost on Direct Wasm for scalar bases (SPEC.md:974-977).
2. The audit point is implicit: every function in the module can build the
   value, and no declaration says which operations leave the module.
3. Unwrap needs a hand-written getter per type, so naming drifts (`value`,
   `get`, `bytes`, `raw`), against one spelling for one meaning.
4. Nothing stops a module from exporting a getter that returns `[]u8`, after
   which the bytes concatenate into anything.

## 3. Syntax (proposal)

```
distinct type UserId = u64
pub distinct type SafePath = Buffer(u8) { base }
pub distinct type Meters = f64 { wrap, unwrap }
pub distinct type RowId(comptime T: Type) = u64 { unwrap }
```

- `distinct type Name = Base` reads like the alias form (SPEC.md:314) with one
  keyword in front. `distinct` becomes a keyword.
- `Base` is any concrete type: a scalar, a generic application, a fixed
  array, a record, an enum, `Buffer(T)`, another distinct type, or a
  `comptime` parameter of the declaration. `Base` may not be a view (`[]T`,
  `str`), an error union, a context or a capability token (E402): views
  carry origins and tokens carry authority, and neither should gain a second
  name.
- The optional brace list names which of the operations of section 4 are
  exported with the type. Without it they are all module-private. The list
  is legal only on `pub distinct type` (E403 otherwise).
- A cycle through `Base` is E709, as for aliases.
- A generic distinct type takes `comptime` parameters like a generic record
  (SPEC.md:1242). A phantom parameter (`RowId(Order)` against `RowId(User)`)
  is the intended use: two types, one layout.

## 4. Wrap and unwrap (proposal)

Each distinct type has these operations, qualified by the type name in line
with the qualified-call rule (SPEC.md:1493-1496):

| Operation | Signature | Notes |
| --- | --- | --- |
| `Name.wrap(v)` | `(Base) -> Name` | consumes an owning base; copies a copyable one |
| `Name.unwrap(x)` | `(Name) -> Base` | consumes an owning `Name`; copies a copyable one |
| `Name.base(ref x)` | `(ref Name) -> ref Base` | read-only borrow whose origin is `x` |
| `Name.base_mut(mut x)` | `(mut Name) -> mut Base` | declaring module only, never exportable |

Rules:

- W1. `wrap`, `unwrap` and `base` are private to the declaring module unless
  the brace list exports them. A call from another module to an unexported
  one is E401; the message names the declaring module and its brace list.
- W2. `base` is exported whenever `unwrap` is, since a copy can be taken from
  a borrow anyway. Listing `base` alone exports a read-only view without the
  power to take the value out, the useful case for owning bases.
- W3. Outside the module there is no mutable access to the base, so an
  invariant set by the module cannot be broken elsewhere. Inside it,
  `base_mut` is the only spelling, which makes every invariant-breaking site
  greppable.
- W4. Validation is not the compiler's job. A module that guarantees an
  invariant exports a fallible factory (`fn parse(b: []u8) -> Error!SafePath`) and
  keeps `wrap` private: Parse-Don't-Validate with the parser as the only
  door. W400 warns when such a module also exports `wrap`.
- W5. Generic code keeps its defining module's authority (SPEC.md:848-850):
  a generic function in module A instantiated with B's distinct type cannot
  call `wrap` on it unless B exports it.

**The audit point.** For any distinct type, one line answers "who can create
this value": its declaration. `pub distinct type SafePath = Buffer(u8)
{ base }` means only its own module creates a `SafePath`, so a reviewer reads
that module and nothing else, and every `SafePath.wrap` call in the tree is
in that file. Slice 4 adds a listing to `crank dev effects` (the `effects`
command, docs/design/tooling-design.md:103) that prints, per distinct type, its
exported operations and the functions of its module that call `wrap`.

## 5. Checking rules (proposal)

- C1. **No implicit conversion.** `Name` and `Base` are different types at
  every typed boundary: argument, return, field, binding, element, `catch`
  fallback and success wrapping into `E!T` (SPEC.md:652-653). A mismatch is
  E400 with a hint naming `Name.wrap` or `Name.unwrap`. Two distinct types
  over one base do not convert to each other.
- C2. **No cast.** `as` to or from a distinct type is E400, also when the base
  is numeric. `Meters.wrap(x as f64)` is the spelling.
- C3. **No inherited operators.** Arithmetic, bitwise, ordering, `==`,
  indexing, slicing, `for` iteration and literal typing do not apply to a
  distinct value (E404 for operators, E400 for `let d: Meters = 3.0`).
  Equality, ordering and hashing come only from trait impls (section 6).
- C4. **No concatenation with Text or bytes.** A distinct value never
  converts to `[]u8`, `str` or `Text`, so `core.text_builder.push_slice`
  (which takes `[]u8`, core/text_builder.crk:34) and every byte sink reject
  it by C1. A distinct value is also not an argument of `print`, `assert_equal`
  or a format call outside the declaring module unless the type implements
  the formatting trait (E405). This extends the private-field printing rule
  (SPEC.md:844-845) to every distinct type, whatever its base. Inside the
  module `print(Name.base(ref x))` stays possible and visible.
- C5. **Copy and ownership follow the base.** A distinct type over a copyable
  base is copyable; over an owner it is an owner with the base's cleanup
  plan; over an affine type it is affine. No new ownership rule.
- C6. **Element storage follows the base.** A distinct type over a scalar
  admitted in copyable `Buffer(T)` storage (SPEC.md:162-165) is admitted, and
  a `Buffer(UserId)` is a `Buffer(u64)` in memory.
- C7. **Constants.** `const ROOT: UserId = UserId.wrap(0)` is legal in the
  declaring module for an integer or `bool` base, under the constant rules of
  SPEC.md:287-296. Elsewhere it is E401 unless `wrap` is exported.
- C8. **Matching.** A distinct type over an enum is not matchable outside its
  module (E404); inside it, match on `Name.base(ref x)`.

## 6. Generics and traits (proposal)

- G1. A distinct type is a concrete type for `comptime T: Type`. `Box(UserId)`
  and `Box(u64)` are two instances, counted against the instance bound
  (SPEC.md:1251), with one layout.
- G2. **No impl is inherited.** An `Equal` impl for `u64` does not make
  `UserId: Equal`. An impl for a distinct type lives in the module that declares
  the type or the trait, the existing orphan rule (SPEC.md:1525-1531), so only
  the type's own module gives it behaviour over its base.
- G3. **Forwarding impl.** `impl Equal for UserId = base` forwards each method to
  the base type's impl through `base`. It is legal only in the declaring
  module and only when the base implements the trait (E223 otherwise). It
  emits no function: trait calls are already rewritten to direct calls of
  the impl function before IR (SPEC.md:1512-1516), and the forwarding impl
  rewrites to the base impl's function. One line replaces a hand-written
  impl per trait.
- G4. A bound `T: Equal` is satisfied by a distinct type only through G2 or G3.
- G5. `keypolicy P(UserId) { hash: h, equal: eq }` needs `h(UserId) -> u64`
  and `eq(UserId, UserId) -> bool`. They unwrap, so they sit in the declaring
  module or `unwrap` is exported. Registration rules (E184) are unchanged.

### Checker ID trial

The [checker](../../applications/type_checker/checker/ids.crk) already
separates expression and statement positions with two one-field records.
The [trial](../../tests/pass/checker-tagged-ids.crk) keeps their names
as aliases of `Place(ExprTag)` and `Place(StmtTag)`. Both tags use
`distinct type` over `u8`. Neither is stored. One generic `Equal`
implementation compares the `at` field. The [negative case](../../tests/reject/checker-tagged-ids.crk)
requires E103 when a statement position reaches an expression lookup.

The [fixture](../../tests/test_checker_tagged_ids.py) substitutes just
those declarations in a temporary checker, retaining the original
[tree accessors](../../applications/type_checker/checker/tree.crk).
It checks the explicit `buffer.reserve(ids.StmtId, mut heap, 8)` spelling
used by [inference](../../applications/type_checker/checker/infer.crk).
For both native64 and wasm32 the original and trial layouts have size
and alignment four, with `at` at offset zero. The conformance corpus
checks arena consumption for both buffer types at 16 and 80 elements,
plus lookup, equality and the absent-expression sentinel. These checks
make no claim about calling convention or execution speed.

Keep the concrete records. For these two IDs the trial needs six
declarations in place of four. It preserves the same lookups but adds
two tags and a generic place type to understand. Reconsider a shared
type when multiple tables need a common operation beyond equality.

## 7. Layout and lowering (proposal)

The checker erases every distinct type to its base after type checking and
before IR lowering, as it once erased the private fields of `IO`
(SPEC.md:785-788). `wrap`, `unwrap`, `base` and `base_mut` lower to their
operand: a move, a copy or a borrow of the same storage.

| Backend | Representation | Calling convention |
| --- | --- | --- |
| Interpreter | the base value; no wrapper object | unchanged |
| Native C | the base C type; no `struct` | the base's |
| Clang Wasm | as native | the base's |
| Direct Wasm | the base's valtype or storage layout | a scalar base stays a Wasm value, not an addressed snapshot (contrast SPEC.md:974-977) |

- L1. Size, alignment and stride equal the base's on every target, including
  64-bit `usize` on wasm32.
- L2. Instances that erase to the same concrete types could share one emitted
  function. Slice 1 emits per instance as today; sharing is a later size
  optimization behind the count gate.
- L3. **Exports.** A distinct type in an entry-module export signature lowers
  to its base in `module.h` and the manifest (HOST-ABI.md:10-14). It is
  admitted in a parameter only when its module exports `wrap`, because the
  host adapter would otherwise construct a value no Crank code outside the
  module may construct (E406). In a result it needs `unwrap` exported.
  `extern` signatures follow the same rule.
- L4. Diagnostics and `crank dev ir` print the source name; the type table
  keeps it for messages only.

Zero cost when unused: no keyword use, no type-table entry, no change to
emitted code (verifiable with `tools/bench/bench_changed.py`'s count gate, as the host
token slice did, SPEC.md:792-796).

## 8. What it serves

### 8.1 SafePath and UntrustedText

```
// core/path.crk (proposal)
pub distinct type SafePath = Buffer(u8) { base }
export fn parse(space: mut Allocator, raw: []u8) -> Error!SafePath

// core/untrusted.crk (proposal)
pub distinct type UntrustedText = text.Text
export fn escape_html(space: mut Allocator, t: ref UntrustedText) -> mem.Error!text.Text
```

- `SafePath` exports `base` only: callers read the validated bytes but never
  build one. The capability design uses it as the storage behind its
  segment-typed `Path` (docs/design/capability-effects-design.md section 5).
- `UntrustedText` exports nothing. By C4 it cannot be pushed into a
  `TextBuilder`, printed or compared; the only ways out are its module's
  sanitizers, each returning ordinary `Text`. Readers of attacker-controlled
  input return it (stdlib proposal, not this slice).

### 8.2 MonotonicInstant, WallInstant, Duration

Built for the monotonic clock as compiler-known types, since `time` is a
compiler-known name until `core:time` exists: `time.now(clock)` returns a
`time.Instant` and spans are `time.Duration`, with the operators between
them in the checker instead of a `since` function (SPEC.md "Clocks and
deadlines"). Still a proposal: the wall clock, and the module form below.

```
pub distinct type MonotonicInstant = i64
pub distinct type WallInstant = i64
pub distinct type Duration = i64 { wrap, unwrap }
export fn now(clock: ref MonotonicClock) -> MonotonicInstant
export fn since(later: MonotonicInstant, earlier: MonotonicInstant) -> Duration
export fn wall_now(clock: ref WallClock) -> WallInstant
```

Mixing a wall instant with a monotonic one is E400, because no function takes
one of each. `Duration` is freely constructible (it is a span); instants are
not, so an instant always comes from a clock. Every value stays an `i64` in
registers, so the cancellation-token encoding (SPEC.md:1451-1452) is
unchanged.

### 8.3 SqlQuery and ShellCmd builders (later)

```
pub distinct type SqlQuery = text.Text
export fn query(comptime fragment: str) -> SqlQuery
export fn bind_text(q: SqlQuery, value: ref UntrustedText) -> mem.Error!SqlQuery
export fn bind_i64(q: SqlQuery, value: i64) -> mem.Error!SqlQuery
```

The builder module keeps `wrap` private. Its only entry for code text is a
comptime string fragment, so code text is always a literal in the source;
runtime values enter only through `bind_*`, which emit placeholders and keep
values apart from code. `ShellCmd` has the same shape with an argument vector
and no shell. Both need comptime `str` parameters and wait for the generics
and text-formatting designs; docs/status/language-gaps.md:227 lists them at
priority L.

## 9. Relation to `keypolicy`

| | `keypolicy P(K)` | `distinct type N = B` |
| --- | --- | --- |
| Carries a value | no: a tag type retained in `Map(K,V,P)` | yes: the base value |
| Purpose | selects hash and equality functions for K | separates values that share a representation |
| Checked registration | E184, E185 (SPEC.md:1399-1400) | E400-E406 |
| Runtime | constant-folded check, direct calls (SPEC.md:1397-1398) | erased |

They compose: `Map(UserId, V, ByUserId)` with
`keypolicy ByUserId(UserId) { ... }`. `keypolicy` stays the only policy
wrapper, as docs/status/language-gaps.md:329-330 states; `distinct` is not a policy
mechanism and does not replace it.

`time.Clock` (SPEC.md:1464) does not become a distinct type: tokens must stay
unforgeable records (E141), and rule E402 keeps tokens out of distinct bases.

## 10. Comparison (from memory, unverified)

| Language | Form | Zero-cost | Construction control |
| --- | --- | --- | --- |
| Rust | `struct N(B);`, `#[repr(transparent)]` for ABI | yes with the attribute | field privacy per module |
| Go | `type N B` | yes | none: `N(b)` converts anywhere |
| Zig | `enum(u64) { _ }`, integers only | yes | none: `@enumFromInt` anywhere |
| Haskell | `newtype` | yes | export list hides the constructor |
| Nim | `distinct` with `{.borrow.}` | yes | conversion anywhere |

Crank takes Haskell's control (an export list on the operations) and Rust's
transparent ABI, and refuses construction anywhere as in Go and Nim.

## 11. Slice plan

| Slice | Content | Gate |
| --- | --- | --- |
| 1 | parse `distinct type`; type identity, `wrap`/`unwrap`/`base`, C1-C5, E400-E404; erase before IR | a tests/reject fixture per code; four-backend differential on `UserId` and `Buffer(UserId)`; count gate flat for programs without `distinct` |
| 2 | brace list and privacy W1-W5; exports L3 (E406) | fixtures for each operation exported and not |
| 3 | traits G2-G4 and forwarding impl | `Map(UserId, ...)` with a keypolicy on all backends |
| 4 | printing and formatting rule C4 (E405); audit listing | fixture printing an `UntrustedText` outside its module |
| 5 | migrate `core.text.Text`; adopt in `core:time` and `core:path` | count gate on the text benchmarks |

## 12. Diagnostic codes

Checked against SPEC.md at 9b601f41: it uses E001-E004, codes in E101-E399
(with gaps), E700-E769, E800-E819 and E900-E909. No E4xx code appears in
SPEC.md, in any file under docs/, or in the registry on `docs/design-order`
(docs/design/design-order.md section 3 there, whose table ends at E389). This design
takes **E400-E409 and W400-W409**; docs/design/capability-effects-design.md takes
E410-E419. The registry owner adds both rows.

| Code | Meaning |
| --- | --- |
| E400 | distinct type mixed with another type at a typed boundary or in `as`, or a literal given a distinct type; hint names `wrap`/`unwrap` |
| E401 | `wrap`, `unwrap`, `base` or `base_mut` used outside the declaring module without being exported |
| E402 | base is a view, `str`, error union, context or capability token |
| E403 | brace list on a non-exported declaration, unknown operation name, or `base_mut` listed |
| E404 | operator, indexing, iteration or `match` on a distinct value |
| E405 | distinct value printed, given to `assert_equal` or formatted outside its module without the formatting trait |
| E406 | distinct type in an export or `extern` signature whose module does not export the operation the boundary needs |
| E407-E409 | reserved |
| W400 | `wrap` exported by a module that also exports a fallible factory for the type (the factory is bypassable) |

E709 (cycle) and E223 (trait not implemented) are reused unchanged.

## 13. Open questions for the owner

1. **Keyword placement.** `distinct type N = B` or `type N = distinct B`?
   *Recommendation:* the former; the modifier sits where `export` does and the
   alias form stays recognisable.
2. **Reverse docs/status/language-gaps.md 4.4?** It decided "no new mechanism".
   *Recommendation:* reverse it. The record convention costs an addressed
   snapshot on Direct Wasm (SPEC.md:974-977) and leaves the audit point
   implicit. The record form stays legal for values with several fields.
3. **Inherit `==` by default?** *Recommendation:* no. `impl Equal for N = base`
   is one line and keeps behaviour explicit. Revisit if slice 5 needs more
   than ten forwarding lines in `core/`.
4. **Arithmetic for unit-like types such as `Meters`.** *Recommendation:*
   none in the language; the module writes named functions. Operator
   overloading is a non-goal (docs/design/numerics-design.md section 1).
5. **Share specializations across distinct instances (L2)?**
   *Recommendation:* not in slice 1; measure binary size on a program with
   many `RowId(T)` instances first.
6. **Migrate `Text` (slice 5)?** *Recommendation:* yes if the count gate is
   flat; it removes hand-written getters and makes `Text` the reference
   example.
