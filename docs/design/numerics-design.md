# Numerics: integers, floats, conversions and SIMD (design)

Status: partly built.

- Built: the `int.*` functions and the narrow integers (#178, SPEC.md "Integer functions"), `0x`,
  `0o` and `0b` literals, `float.sqrt` and bit casts, `core:float` sums (SPEC.md "Float sum and dot
  library") and ten 128-bit vector shapes on all four backends (#242 to #251, SPEC.md "Explicit
  SIMD"). A cast that reports is `int.convert`. `core:math` (N5) with the functions of `f64`, also
  rounding, minimum and maximum: [reference](../reference/math.md).
  [S4](wider-simd.md) adds ten 256-bit shapes.
- Not built: `base:float` as a module with intrinsics (rounding and minimum are in `core:math`; there
  is no saturating conversion to an integer), `int.saturate` and `_` in numbers.

Written 2026-12-10. "Today" and line numbers refer to origin/dev at 3db5a65.

Scheduling update (2026-12-18): explicit vectors are roadmap phase A2, a
feature to complete on all four backends before dedicated performance phase A
(after portability, phase E). The slice dependencies and measurable exits
below still apply. See [the roadmap](../../ROADMAP.md#phases-ahead).

Evidence labels: **measured** has a command and an artifact path in
section 11; **verified** means the cited page was fetched on 2026-12-10;
**unverified** means the claim is from memory and the URL is where to check
it; **estimate** is a target, not a measurement.

## 1. Goals

| Crank goal | What it means for numerics |
| --- | --- |
| Beat C, Rust, Go and Zig | Checks must be removable by proof, and the escape hatches (wrapping, saturating, vectors) must lower to one machine instruction. |
| Safety | No operator has undefined or silently wrapped results. Build mode never changes arithmetic. |
| Zero cost when unused | No helper, flag, header or Wasm feature is emitted for a module that does not use it. |
| One failure rule | A trap is a bug and aborts. A recoverable numeric failure is an `E!T` call written with `try` on the line where it can fail. Nothing is sticky or deferred. |
| Qualified calls | `int.wrapping_add(a, b)`, never `a.wrapping_add(b)`. |
| No hidden intent in naming | The name states the overflow behaviour. No sigil operators, no wrapping types, no mode switches. |
| Differential parity | Interpreter, native, Clang Wasm and Direct Wasm agree on every result bit and every trap. |

Non-goals: arbitrary precision, 128-bit integer types, decimal floats,
rounding-mode or floating-point exception access, runtime CPU dispatch,
operator overloading.

## 2. Today (confirmed)

- **Types.** `i32 i64 u8 u32 u64 usize f32 f64` and nothing else
  (crank_lang/frontend/frontend.py:233, crank_lang/backends/shared/backend_ops.py:108). There is no `i8`, `i16`, `u16` or
  `isize`. `usize` is 64 bits on every target, including wasm32
  (SPEC.md:599, crank_lang/backends/shared/backend_ops.py:110).
- **Overflow is checked by default: confirmed.** `+ - * <<` on every integer
  type, signed and unsigned, carry an OVERFLOW check against the exact
  mathematical result (crank_lang/backends/shared/backend_ops.py:141-142; SPEC.md:409, SPEC.md:612). The
  interpreter raises R002 (crank_lang/interpreter/runtime.py:248); native uses
  `__builtin_*_overflow` or a division test for 64-bit multiply
  (crank_lang/backends/c/backend.py:1297-1307); Direct Wasm checks at the type's own width
  (crank_lang/backends/direct_wasm/wasm_numeric.py:143-187, u8 at :211). `--release` changes the Clang level
  only (crank.py:221); it never removes a check.
- **Checks are dropped only by proof**: range facts (SPEC.md:483-488) and
  additions bounded by call count, which lower to a defined 64-bit wrapping
  add (SPEC.md:409-434).
- **Wrapping exists for u64 only**: `wrapping_add`, `wrapping_mul`
  (SPEC.md:121-124, crank_lang/frontend/frontend.py:1803-1804, crank_lang/backends/c/backend.py:799-801,
  crank_lang/backends/direct_wasm/direct_wasm.py:634, crank_lang/interpreter/runtime.py:924-926). No subtraction, no other width, no
  saturating or fallible form.
- **Division** truncates toward zero and the remainder takes the dividend's
  sign (crank_lang/backends/shared/backend_ops.py:10). A zero divisor traps (crank_lang/backends/shared/backend_ops.py:133,
  crank_lang/interpreter/runtime.py:574 R005). `MIN / -1` traps; `MIN % -1` is 0
  (crank_lang/backends/shared/backend_ops.py:134-138).
- **Shifts.** The count must be in `[0, width)` or the shift traps
  (SPEC.md:567, crank_lang/backends/shared/backend_ops.py:140, crank_lang/interpreter/runtime.py:579). `<<` is checked
  multiplication by `2**count`, so it traps when a set bit would be lost
  (crank_lang/backends/shared/backend_ops.py:11, crank_lang/backends/c/backend.py:1309-1331). `>>` is arithmetic for signed
  and logical for unsigned (crank_lang/backends/shared/backend_ops.py:12).
- **Floats** are IEEE 754 and arithmetic never traps (SPEC.md:569-573,
  crank_lang/backends/shared/backend_ops.py:14-16). Emitted C is built with
  `-ffp-contract=off -fno-fast-math` (crank_lang/backends/c/backend.py:1740); `-O3` keeps both
  (crank_lang/backends/c/backend.py:1755-1757). NaN payload bits are unspecified and NaN prints as
  `nan` (SPEC.md:573, SPEC.md:711-712).
- **Inconsistency found.** `sqrt` traps on a negative argument on every
  backend (crank_lang/interpreter/runtime.py:947, crank_lang/backends/c/backend.py:827, crank_lang/backends/direct_wasm/wasm_numeric.py:295), although
  SPEC.md:569 says float arithmetic never traps. `-0.0` and NaN pass the
  guard, because `x < 0` is false for both.
- **Conversions.** `as` is the only numeric conversion, numeric types only
  (crank_lang/frontend/frontend.py:765-766, crank_lang/frontend/frontend.py:1563-1566 E103). It is checked: a value
  the target cannot represent traps (crank_lang/backends/shared/backend_ops.py:147-161, crank_lang/interpreter/runtime.py:248);
  a NaN, an infinity or an out-of-range float traps when cast to an integer
  (SPEC.md:573, crank_lang/backends/shared/backend_ops.py:18, :155, crank_lang/interpreter/runtime.py:243). Casts to floats
  never trap (crank_lang/backends/shared/backend_ops.py:16). There is no implicit widening; only
  unsuffixed literals take their type from context (crank_lang/frontend/frontend.py:1064).
- **Literals** are decimal only: `int(text)` or `float(text)`
  (crank_lang/frontend/frontend.py:713).
- **Boundaries.** `extern` admits `i32 u32 i64 u64 f32 f64` and byte
  slices; narrow integers and `usize` are excluded (SPEC.md:28-29,
  SPEC.md:727-731, crank_lang/frontend/frontend.py:1981). Exports validate u8 and bool ranges
  (SPEC.md:706).
- **SIMD.** None. The Direct Wasm code reader rejects SIMD opcodes
  (crank_lang/backends/direct_wasm/wasm_code.py:4, :92). Native code still gets SSE2 from Clang's
  auto-vectoriser (section 11).

## 3. Integer rules

**I1. Operators stay checked, in every build.** `+ - * <<` and unary `-`
trap when the mathematical result is outside the type. There is no flag,
attribute, block or build mode that changes this.

**I2. Named operations in `base:int`.** Each is generic over every integer
type; both operands and the result have the same type, inferred from the
arguments as `buffer.fill` infers `T` today (SPEC.md:157).

| Call | Result | Fails |
| --- | --- | --- |
| `int.wrapping_add/sub/mul(a, b)`, `int.wrapping_neg(a)` | low N bits of the exact result | never |
| `int.wrapping_shift_left(a, count)` | bits shifted out are dropped | traps unless `count < N` |
| `int.saturating_add/sub/mul(a, b)` | exact result clamped to the type | never |
| `try int.checked_add/sub/mul(a, b)` | `number.Error!T` | fails with `Overflow` |
| `try int.checked_div/rem(a, b)` | `number.Error!T` | error on a zero divisor or `MIN / -1` |
| `int.add_carry(a, b, carry_in: bool)` | `int.Carry(T) {value, carry}` | never |
| `int.mul_wide(a, b)` | `int.Wide(T) {low, high}` | never |
| `int.floor_div(a, b)`, `int.floor_rem(a, b)` | rounds toward negative infinity; remainder has the divisor's sign | traps as `/` does |
| `int.rotate_left/right(a, count)` | rotation | traps unless `count < N` |
| `int.count_ones`, `int.leading_zeros`, `int.trailing_zeros`, `int.byte_swap` | as named; the zero input gives N | never |
| `int.min_value(T)`, `int.max_value(T)` | comptime constants | never |

The three families are distinct on purpose: *wrapping* is modular arithmetic
(hashes, checksums, ring indices), *saturating* is clamping (audio, pixel,
counters), *checked* turns a would-be trap into an error the caller handles
with `try` or `catch`. `mul_wide` exists because wyhash-style mixing
needs the high half and wasm32 has no 128-bit multiply: emitted C already
carries a private `__multi3` for it (crank_lang/backends/c/backend.py:33-34).

**I3. No sigil operators and no wrapping types.** Zig's `+%`, `+|` and
Swift's `&+` are compact, but one character decides whether a line can
trap; Rust's `Wrapping<T>` moves the decision to a declaration far from the
arithmetic. Both hide intent at the line that matters.

**I4. Division and remainder** keep today's rules (section 2). `/` and `%`
truncate; flooring is a named call.

**I5. Shifts** keep today's rules. `<<` stays checked multiplication; code
that wants bits to fall off says `int.wrapping_shift_left`. A count outside
`[0, width)` always traps, including in the wrapping and rotate forms: there
is no masked count (unlike Rust's `wrapping_shl`) and no "shift by 64 gives
0" (unlike Go).

**I6. Constant operands that always trap are compile errors** (E382): a
literal zero divisor, a literal shift count outside the width, and constant
arithmetic outside the type.

**I7. Legacy spellings.** Bare `wrapping_add` and `wrapping_mul` are E384, which names
`int.wrapping_add/mul`.

## 4. Narrow integers and usize

**W1. Add `i8`, `i16`, `u16`.** With `u8` they complete 8/16/32/64 in both
signs. No `isize` (a signed 64-bit count is `i64`), no 128-bit types
(`mul_wide` and `add_carry` cover the uses).

**W2. Arithmetic is at the type's own width.** There is no C-style promotion
to `int`: `u8` 200 + 100 traps, as it does today (crank_lang/backends/direct_wasm/wasm_numeric.py:211-214).
Mixed-width operands are a type error; widen with `as`.

**W3. Storage.** A narrow value occupies exactly its width in records,
arrays, buffers and slices, with natural alignment. In locals and on the Wasm
operand stack it lives in an i32 kept normalised (zero- or sign-extended), so
comparisons and widening casts need no fix-up.

**W4. `usize` stays 64 bits everywhere and stays distinct from `u64`.**
One width keeps results identical between native and wasm32; a distinct type
keeps "this is a count or index" visible. Conversion is `as`, and
`u64 as usize` is free (range proof, SPEC.md:486-488). Checks run on the
64-bit value before any narrowing to a wasm32 address (SPEC.md:619-620).

**W5. Boundary gaps closed.**

| Boundary | Today | Rule |
| --- | --- | --- |
| `extern "C"` scalars | six types (SPEC.md:28-29) | add `u8 i8 u16 i16` as `uint8_t` .. `int16_t`, and `usize` as `size_t`. Native only, and native requires 8-byte pointers, so the widths agree. A returned narrow value is range-checked on entry to Crank; C's promotion makes the upper bits untrusted. |
| Wasm host imports and exports | i32/i64 carriers, u8 and bool range-validated (SPEC.md:706) | narrow types use an i32 carrier and are validated the same way; `usize` uses i64. A value outside the declared type traps at the boundary. |
| `[]u16` etc. across `extern` | byte slices only | unchanged in this design; the interop design owns slice layouts. |

Anything else in a boundary position is E383.

## 5. Float rules

**F1. IEEE 754 binary32 and binary64, round to nearest even, always.**
`+ - * /` never trap. f32 arithmetic rounds to f32 at every operation
(crank_lang/backends/shared/backend_ops.py:14); the interpreter keeps emulating that (crank_lang/interpreter/runtime.py:239-241).

**F2. Fast-math is never implicit and there is no switch for it.** No
reassociation, no reciprocal substitution, no "no NaNs" assumption, no
contraction: `a * b + c` is two roundings on every backend. The build flags
in crank_lang/backends/c/backend.py:1740 are part of the language contract, not tuning. Code that
wants a reassociated reduction writes it with explicit vectors (section 7),
where the order is in the source.

**F2a. Float `sum` and `dot` for slices.** `core:` has no sum yet, and a plain
loop keeps its order, so Clang does not vectorise it. A library `sum` and `dot`
over float slices in a fixed pairwise order give the same bits on all four
backends and still vectorise. Measured first (B6) before they are added.
Built as `core:float` (`float.sum(T, items)`, `float.dot(T, left, right)`): a
balanced tree over runs of at most 128 elements, each run eight lanes joined
by a fixed tree, then its tail in order; SPEC.md "Float sum and
dot library" states the order.

**F3. `base:float` holds the operations IEEE defines exactly**, so all four
backends agree bit for bit: `float.sqrt`, `float.abs`, `float.floor`,
`float.ceil`, `float.truncate`, `float.round_ties_even`, `float.copy_sign`,
`float.min`, `float.max`, `float.is_nan`, `float.is_finite`,
`f64_to_bits`, `f32_to_bits`, `f64_from_bits`, `f32_from_bits`.

- `float.sqrt` of a negative number is NaN and does not trap. This removes
  the inconsistency in section 2 and removes a branch that can block
  vectorisation where Clang cannot prove the sign. Bare `sqrt` keeps its
  trap, so no existing program changes silently. (Since 2026-12-25 bare `sqrt`
  is E384 and no trap remains.)
- `float.min/max` are IEEE 754-2019 minimum/maximum: NaN if either operand
  is NaN, and `-0.0 < +0.0`. That is Wasm's `f64.min`; emitted C spells it
  out rather than calling `fmin`, which ignores NaN.
- `==` and ordering follow IEEE (NaN is unordered, `-0.0 == 0.0`).
  `float.total_order(a, b) -> i32` gives the IEEE totalOrder predicate for
  sorting and map keys.

**F4. Transcendentals live in `core:math`, written in Crank.** `sin`, `exp`,
`pow` and friends are not correctly rounded in any libm, and libms differ,
so calling the host's would break parity. One Crank implementation compiled
by all four backends is identical by construction. Built 2026-12-25, see
[the reference](../reference/math.md) for its functions and measured errors.

**F5. NaN.** Operations produce a quiet NaN; payload and sign bits are
unspecified (SPEC.md:712); `f64_to_bits` or `f32_to_bits` of a computed NaN is
the one place a program can observe that. A pattern made by `f64_from_bits` or
`f32_from_bits` is kept bit for bit, signalling NaNs included. Differential tests compare NaN class only.

## 6. Conversions

**C1. `as` is value-preserving or it traps.** Unchanged (section 2).
Integer to float rounds to nearest even and never traps; f64 to f32 rounds and
may give an infinity; float to integer truncates toward zero and traps on NaN,
infinity or out of range.

**C2. No implicit numeric conversion, including lossless widening.** Zig and
C widen silently; Crank keeps one visible conversion so a reader can see every
width change. The check on a widening `as` is already proven away.

**C3. Named lossy conversions.** The target type is the first argument.

| Call | Meaning |
| --- | --- |
| `int.truncate(T, x)` | keep the low bits of an integer (two's complement reinterpretation when widths match) |
| `int.saturate(T, x)` | clamp an integer into T |
| `try int.checked_cast(T, x)` | `number.Error!T`; error where `as` would trap |
| `float.to_int_saturating(T, x)` | truncate toward zero, clamp, NaN gives 0 |
| `try float.checked_to_int(T, x)` | `number.Error!T`; error on NaN, infinity or out of range |
| `f64_to_bits`, `f32_to_bits`, `f64_from_bits`, `f32_from_bits` | bit reinterpretation, f32 with u32 and f64 with u64 |

**C4. Literals.** Add `0x`, `0o`, `0b` integer literals and `_` digit
separators. No type suffixes: the type comes from context or an annotation. A
literal outside its type, or a malformed one, is E381.

## 7. SIMD

The [first-slice proposal](simd-first-slice.md) refines S1 and S2 into one
public four-backend increment, pending the owner decisions listed there.
The larger operation set, scalar fallback and later slices below still
describe the intended A2 scope.

**S1. One portable type, in `base:simd`.**
`simd.Vector(comptime T: Type, comptime N: usize)` using the existing
comptime parameters (SPEC.md:69). `T` is any integer or float type except
`usize`. The first slices accept `T.bits * N == 128` only: `(u8,16)`,
`(u16,8)`, `(u32,4)`, `(u64,2)`, the signed forms, `(f32,4)`, `(f64,2)`.
256-bit shapes come later (slice S4) and lower to two halves where the target
has nothing wider. There is no "native width" type: lane count is in the
source, so results never depend on the CPU. Other shapes are E385.

**S2. Vectors are plain copyable values.** No allocation, no capability, no
failure. They may be locals, parameters, results, record fields and array or
buffer elements, with 16-byte alignment. They are not admitted in `extern` or
export signatures (E389).

**S3. No operators on vectors; every operation names its behaviour.**
`+` on integer lanes would have to pick trap or wrap without saying so.
`==` is the one operator kept: it compares whole values and returns `bool`,
like `==` on records. A lane-wise compare is the named `simd.equal`, which
returns a mask.

| Group | Calls |
| --- | --- |
| Build and access | `simd.splat(T, N, x)`, `simd.from_array(a)`, `simd.to_array(v)`, `simd.extract(v, lane)`, `simd.replace(v, lane, x)`; `lane` is a comptime constant (E386) |
| Memory | `simd.load(T, N, items: []T, at: usize)`, `simd.store(items: mut []T, at: usize, v)`; any alignment; trap unless `at + N <= items.len`, like `load_little_endian` (SPEC.md:125-126) |
| Integer lanes | `simd.wrapping_add/sub/mul`, `simd.saturating_add/sub` (8- and 16-bit lanes), `simd.bit_and/or/xor/not`, `simd.shift_left/right(v, count)` with one scalar count that traps unless below the lane width, `simd.min/max` |
| Float lanes | `simd.add/sub/mul/div`, `simd.sqrt`, `simd.abs`, `simd.min/max` (same definition as `float.min/max`), `simd.select_less(a, b)` = `b < a ? b : a` per lane |
| Compare and select | `simd.equal`, `simd.less`, `simd.less_equal` give `simd.Mask(T, N)`; `simd.select(mask, a, b)`, `simd.any(mask)`, `simd.all(mask)`, `simd.bitmask(mask) -> u32` |
| Rearrangement | `simd.shuffle(a, b, indices)` with comptime indices; `simd.table_lookup_bytes(table, indices)` where an index of 16 or more gives 0 |
| Reduction | `simd.reduce_wrapping_add` (integers); `simd.reduce_add` (floats) with the fixed pairwise order `(l0 + l1) + (l2 + l3)`; `simd.reduce_min/max` |

There is no checked (trapping) lane arithmetic and no integer lane division.
Float lane results are bit-identical to the scalar operation on each lane, so
parity needs nothing new. A wrong element type for an operation is E387
(`simd.add` on integer lanes: say `wrapping_add` or `saturating_add`); a
shape mismatch is E388.

**S4. Semantics chosen where targets differ.** The rule is Wasm SIMD128's,
because it is the only one of the three with a single normative definition:
out-of-range byte-table indices give 0, `min/max` propagate NaN, integer
adds wrap, `bitmask` packs the top bit of each lane (verified, Wasm SIMD
proposal). x86 needs short fix-up sequences for `table_lookup_bytes`,
float `min/max` and unsigned compares, and NEON needs one for `bitmask`
(unverified); `simd.select_less` is the form that is one instruction
everywhere. Relaxed SIMD is excluded: its results vary by engine.

**S5. The fallback is scalar code with the same results.** A backend or
target without vector instructions computes lane by lane. No program is
rejected for lacking SIMD and no result changes.

**S6. Auto-vectorisation is not part of the language.** Clang keeps doing it
on native and Clang Wasm where checks do not stand in the way; nothing here
promises it.

## 8. Lowering per backend

| Feature | Interpreter | Native C | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- | --- |
| wrapping | Python int masked to N bits, as crank_lang/interpreter/runtime.py:926 | unsigned arithmetic in the same-width type, cast back (crank_lang/backends/c/backend.py:801 pattern) | same C | bare `iNN.add/sub/mul`, then extend for narrow types (crank_lang/backends/direct_wasm/direct_wasm.py:634 pattern) |
| saturating | clamp | `__builtin_*_overflow` then select the bound | same C | compare and `select`; no branch |
| checked `E!T` | Result value | overflow flag feeds the existing error result | same C | flag feeds the hidden result slot (SPEC.md:678-680) |
| `mul_wide` | Python int | `unsigned __int128` | same C plus the existing `__multi3` (crank_lang/backends/c/backend.py:33) | four `i64.mul` on 32-bit halves |
| bit counts, rotate | Python | `__builtin_popcountll/clzll/ctzll` with the zero case made explicit | same C | `popcnt/clz/ctz/rotl/rotr` |
| `i8 i16 u16` | bounds in `coerce` (crank_lang/interpreter/runtime.py:245-248) | `int8_t` etc. with `__builtin_*_overflow` into a narrow result | same C | i32 carrier, `load8_s/u`, `load16_s/u`, `store8/16`; overflow as the u8 path (crank_lang/backends/direct_wasm/wasm_numeric.py:211) |
| `float.sqrt` | `math.sqrt` guarded to return NaN | `__builtin_sqrt`, no guard | same C | `f64.sqrt`, no guard |
| `float.min/max` | explicit NaN and zero cases | explicit sequence, not `fmin` | same C | `fNN.min/max` |
| `to_int_saturating` | clamp | ordered compares then cast | same C | `iNN.trunc_sat_fNN_s/u` (0xFC prefix; crank_lang/backends/direct_wasm/wasm_code.py:86-90 decodes that prefix) |
| `core:math` | interprets the Crank source | compiled Crank | compiled Crank | compiled Crank |
| vectors | tuple of lane values through the scalar rules | Clang vector extension types, `__builtin_shufflevector`, `__builtin_convertvector`; SSE2 and NEON are baseline; other targets scalarise in Clang | same C with `-msimd128` added only when the module uses `base:simd`; `--wasm-simd off` omits the flag and Clang scalarises | slice S2: N scalar locals per vector. Slice S3: `v128` (type 0x7B, 0xFD opcodes), which needs crank_lang/backends/direct_wasm/wasm_code.py and crank_lang/backends/shared/wasm_binary.py to accept them |

The module manifest (`module.json`) records `simd128` as a required feature
when it is used, so a host can refuse early. The [first-slice proposal](simd-first-slice.md#5-owner-decisions-before-implementation)
asks the owner to place feature metadata in a separate artifact to preserve
the current flat export manifest. `--target-cpu` stays opt-in
(crank_lang/backends/c/backend.py:1544-1556) and never changes results. The count gate
(ROADMAP.md:34-36) needs weights for vector opcodes before slice S3: 1 for
lane arithmetic and 16 for `f64x2.div/sqrt` (estimate, two scalar f64 ops).

## 9. Interaction with other designs

- **Memory** (`docs/design/memory-design.md` on `docs/memory-design`). Numerics
  allocates nothing and takes no allocator. Sizes and counts stay `usize`;
  `--memory-limit` values with units are parsed with checked multiplication
  so a unit suffix cannot overflow silently. Vector fields raise a record's
  alignment to 16, so arenas, pools and slabs must honour 16-byte alignment
  requests; that is the only new demand on allocators.
- **Concurrency** (`docs/design/concurrency-design.md` on `docs/concurrency-design`).
  Every type here is copyable and may cross a `spawn` under the existing rule
  (E304). There is no rounding mode or exception flag state, so tasks cannot
  observe each other through the float environment. Atomics are not part of
  this design; when they arrive their arithmetic follows I2's naming
  (`wrapping` in the name).
- **Collections** (`docs/reference/collections.md` on `feat/collections`). New modules
  `base:int`, `base:float`, `base:simd` (intrinsics, no OS) and `core:math`
  (depends on `base:float` only). `base:` admits a fixed module list (E292),
  so that list gains a name in the slice that adds each module. No existing
  `core/*.crk` file moves. Hash code in the map work uses
  `int.wrapping_mul`, `int.mul_wide`, `int.rotate_left`.
- **Traits** (`feat/traits-2`). The `base:int` calls are compiler intrinsics
  over the built-in types, not trait methods, and there is no operator
  overloading. A bound such as "any integer" for user generics is a traits
  question (E225 applies when a bound does not provide an operation).
- **One failure rule.** Only the `checked_*` calls return `number.Error!T`, and each
  fails on its own line. Vectors carry no error state.
- **C interop.** W5 widens the scalar set; vectors stay out (E389).

## 10. Comparison

| Topic | Crank (this design) | C | Rust | Go | Zig | Odin |
| --- | --- | --- | --- | --- | --- | --- |
| `+` overflow | traps in every build | signed is undefined, unsigned wraps (unverified) | panics in debug, wraps in release (verified) | wraps (unverified) | illegal behaviour, checked in safe modes (verified) | unsigned wraps, signed does not panic (verified) |
| Explicit forms | `int.wrapping_*`, `saturating_*`, `checked_*` | C23 `ckd_add` in `<stdckdint.h>` (verified) | `wrapping_*`, `checked_*`, `overflowing_*`, `saturating_*` methods (verified) | `math/bits` (unverified) | `+%`, `+\|`, `@addWithOverflow` (verified) | not stated in the overview |
| Signed division | truncates; `int.floor_div` | truncates (unverified) | truncates; `MIN / -1` always checked (verified) | truncates; zero panics (unverified) | must choose `@divTrunc`, `@divFloor`, `@divExact` (verified) | `%` truncates, `%%` floors (verified) |
| Shift count >= width | traps | undefined (unverified) | panics in debug (verified) | result 0 or -1 (unverified) | count type has log2 bits, so it cannot occur (verified) | not checked here |
| Float to int | `as` traps; named saturating form | undefined when out of range (unverified) | `as` saturates, NaN gives 0 (verified) | implementation-defined (unverified) | illegal behaviour (unverified) | not checked here |
| Narrowing | `as` traps; `int.truncate` | implicit, truncates (unverified) | `as` truncates (verified) | conversion truncates (unverified) | `@intCast` checked, `@truncate` (unverified) | explicit conversion required (verified) |
| Fast-math | none | `-ffast-math`; contraction on by default in GCC (unverified) | none stable (unverified) | may fuse `x*y+z` (unverified) | `@setFloatMode` per block, strict by default (verified) | not checked here |
| SIMD | `simd.Vector(T, N)`, named ops, scalar fallback | vendor intrinsics; compiler vector extensions | `std::simd` is unstable; `std::arch` intrinsics (unverified) | none in the language (unverified) | `@Vector` with operators (verified) | `#simd` types and `core:simd` (verified) |

Swift is the closest relative on integers: operators trap and `&+ &- &*`
wrap (unverified). Crank differs from Rust and Zig in one respect that
matters for benchmarks: their fastest modes drop the checks, Crank's does
not, so every comparison is against Rust with `overflow-checks=yes` and Zig
`ReleaseSafe` (tools/bench/benchmark_programs.py:284-289) and the cost has to be removed
by proof.

Sources:
- C: https://en.cppreference.com/w/c/numeric/ckd_add (verified),
  https://en.cppreference.com/w/c/language/operator_arithmetic,
  https://gcc.gnu.org/onlinedocs/gcc/Optimize-Options.html
- Rust: https://doc.rust-lang.org/book/ch03-02-data-types.html (verified),
  https://doc.rust-lang.org/reference/expressions/operator-expr.html
  (verified), https://doc.rust-lang.org/std/simd/index.html
- Go: https://go.dev/ref/spec#Arithmetic_operators (fetched, but the section
  was cut off, so unverified), https://pkg.go.dev/math/bits
- Zig: https://ziglang.org/documentation/master/ (verified for the rows
  marked)
- Odin: https://odin-lang.org/docs/overview/ (verified for the rows marked)
- Swift: https://docs.swift.org/swift-book/documentation/the-swift-programming-language/advancedoperators/
- Wasm: https://github.com/WebAssembly/simd/blob/main/proposals/simd/SIMD.md
  (verified), https://github.com/WebAssembly/nontrapping-float-to-int-conversions,
  https://github.com/WebAssembly/relaxed-simd
- Clang vectors: https://clang.llvm.org/docs/LanguageExtensions.html
  (verified that `vector_size` types take arithmetic, bitwise, shift and
  comparison operators; the two builtins are unverified)

## 11. Benchmark plan

### 11.1 nbody: the gap is not SIMD, and it does not reproduce on dev

ROADMAP.md:27-29 and :49 record 91.6M instructions for Crank against 70.8M
for C at `-O3`. Measured on origin/dev 3db5a65, 200000 steps (the `large`
case, tools/bench/benchmark_programs.py:197), clang 22.1.8, x86-64, one run each:

| Binary | Instructions |
| --- | ---: |
| C port, `clang -std=c11 -O3 -g` | 70,842,993 |
| Crank `build --target native --release` | 65,245,344 |
| same `module.c` rebuilt by hand (control) | 65,245,322 |
| control with both `sqrt` guards deleted | 65,245,319 |

Crank is at 0.921x of C by instructions. Which commit closed the gap was not
bisected, and the competitor job's exact build was not replayed, so the
ROADMAP figure should be re-measured there before it is edited.

Commands, run from the worktree root with
`S=/tmp/claude-1000/s/531239800460/scratchpad/nb` (artifacts `$S/c/program`,
`$S/crank/program`, `$S/control`, `$S/noguard`; scratch, not kept in the repo):

```
./crank build benchmarks/programs/nbody/main.crk --target native \
    --release --native-artifact exe -o $S/crank
clang -std=c11 -O3 -g -Wall -Wextra benchmarks/programs/nbody/main.c \
    -o $S/c/program -lm
clang -std=c11 -O3 -g -ffp-contract=off -fno-fast-math \
    -Wno-unused-variable -Wno-unused-function $S/crank/module.c -o $S/control -lm
sed -E 's/^( *)if \(u_v_[0-9]+ < 0\) uni_trap\(\);$/\1;/' $S/crank/module.c > $S/noguard.c
clang <same flags> -I $S/crank $S/noguard.c -o $S/noguard -lm
printf '200000\n' > $S/large.in
python3 crank_lang/tooling/native_instruction_profile.py $S/<binary> --input $S/large.in
```

What the disassembly shows (`objdump -d --no-show-raw-insn`, mnemonic counts
in the function holding the step loop: `main` in `$S/c/program.dis`,
`u_function_7` in `$S/crank/program.dis`):

- Both binaries are already SLP-vectorised to SSE2 packed doubles: 4
  `sqrtpd`, 4 `divpd` and 63 `mulpd` in each.
- The `sqrt` guard costs nothing here (65,245,322 against 65,245,319).
  Rule F3 is therefore a semantics fix for nbody, not a speed-up.
- `--target-cpu native` was recorded as 91.6M to 68.6M in the message of
  commit db65a09 (`perf/nbody-native-2`); not re-measured here.

So explicit SIMD is not what nbody needed: scalar source with fixed-size
loops that Clang unrolls and SLP-vectorises already runs fewer instructions
than the C port. nbody stays in the plan as a regression gate: Crank
instructions on `large` must stay at or below the C port's.

### 11.2 Where the new features are measured

Each program ships with its slice, under the count gate, with differential
tests on all four backends. Every target below is an estimate until the
slice lands.

| Id | Program | Exercises | Exit |
| --- | --- | --- | --- |
| B1 | hash-mix: wyhash-style and FNV over a fixed buffer | `int.wrapping_*`, `mul_wide`, `rotate_left` at u32 and u64 | native instructions within 1% of the C port; Direct Wasm emits one `i32.mul` or `i64.mul` per wrapping multiply, no helper call |
| B2 | byte-count: count newlines and word starts in a byte slice | `simd.Vector(u8, 16)`, `equal`, `bitmask`, `count_ones` | at least 4x fewer native instructions than the scalar Crank loop; word-count (1.59x of C, ROADMAP.md:20) re-measured with it |
| B3 | utf8-ascii: ASCII fast path in front of `core.utf8.validate` | `simd.load`, `simd.any` | instructions per byte on ASCII input at or below a C port using the same technique |
| B4 | narrow-records: packets variant with u16 and i16 fields | W1-W3 | record size shrinks as read from `module.layouts.json`; instruction count not above the i32 version |
| B5 | mix-i16: saturating audio mix | `int.saturating_add`, `simd.saturating_add` | scalar: no branch in the loop body (disassembly); vector: one `paddsw` per 8 samples |
| B6 | dot-f64: dot product and sum of a long f64 slice | `simd.Vector(f64, 2)`, `reduce_add` | about 2x fewer instructions than the scalar loop; a strict-IEEE C loop cannot be vectorised without `-ffast-math`, so this is where explicit vectors beat C at equal semantics |
| B7 | nbody (existing) | F3 | at or below the C port, unchanged output |

Evidence for every exit: `python3 tools/bench/bench_changed.py --base origin/dev
--candidate HEAD --samples 1 --max-count-increase 1` for the four-backend
counts, `crank_lang/tooling/native_instruction_profile.py` for native totals and
`tools/profiling/wasm_instruction_profile.py` for Wasm, each with its artifact path.

## 12. Slice plan

| Slice | Content | Measurable exit |
| --- | --- | --- |
| N1 | `base:int` wrapping, saturating, checked, carry, wide, bit counts, rotate, floor division, on the existing types; W380 on the bare spellings | differential tests at every type's bounds on four backends; B1; no count increase on existing programs |
| N2 | `i8 i16 u16`; boundary rules W5; E383 | boundary-value differential tests for every operator and cast pair; B4 |
| N3 | `base:float`; `float.sqrt` without a trap; saturating and checked float-to-int | bit-exact differential tests including signed zeros, infinities, NaN class; B7 |
| N4 | `int.truncate/saturate/checked_cast`; literals C4; E381, E382 | rejection tests for each code; tools/checks/fuzz_differential.py extended to the named casts |
| N5 | `core:math` in Crank | identical bits on four backends for a fixed input table; error bound against a reference recorded in its doc |
| S1 | `base:simd` 128-bit on interpreter, native and Clang Wasm; E385-E389 | lane-wise differential tests against the scalar rules; B2, B3, B5, B6 on native |
| S2 | Direct Wasm scalar fallback for vectors | same differential tests pass on Direct Wasm; modules without vectors are byte-identical to before |
| S3 | Direct Wasm `v128`; count-gate weights | B2 and B6 counts on Direct Wasm at or below Clang Wasm |
| S4 | 256-bit shapes | same results as two 128-bit halves; `--target-cpu x86-64-v3` counts as secondary evidence |

N1 and N3 are independent and can start now. S1 depends on N1 for naming and
on N2 for the 16-bit lanes. The [first-slice proposal](simd-first-slice.md#5-owner-decisions-before-implementation)
asks the owner to approve releasing a subset of S1 together with S2, then
completing S3 and the remaining SIMD operations during A2.

## 13. Diagnostic codes

Block **E380-E389 and W380-W389**, assigned to numerics by the coordinator on
2026-12-10. The registry in `docs/design/design-order.md` on `docs/design-order`
(section 3) does not list this block yet and is not edited here; its owner
records it. The block is full: an eleventh error needs a new assignment.

| Code | Meaning |
| --- | --- |
| E380 | numeric intrinsic applied to a type outside its domain |
| E381 | malformed numeric literal, or literal outside its type |
| E382 | constant operation that always traps (zero divisor, shift count, constant overflow) |
| E383 | numeric type not admitted in this boundary position |
| E384 | removed bare spelling (`wrapping_add`, `wrapping_mul`, `sqrt`) |
| E385 | invalid vector shape or element type |
| E386 | lane or shuffle index is not a comptime constant in range |
| E387 | vector operation not defined for this element type |
| E388 | vector or mask shape mismatch |
| E389 | vector in an `extern` or export signature |
| W380 | not used: the bare spellings went without a warning |

Runtime faults reuse R002 (range) and R005 (division); shifts report R007.

## 14. Open questions for the owner

1. **`sqrt` of a negative number.** Rule F3 makes `float.sqrt` return NaN
   and left bare `sqrt` trapping until it was removed on 2026-12-25. *Recommendation:*
   accept; it makes SPEC.md:569 true without exception. The alternative is to
   document `sqrt` as the one trapping float operation.
2. **Fused multiply-add.** Wasm has no scalar FMA instruction outside relaxed
   SIMD (unverified), so a correctly rounded `float.mul_add` would be a
   software routine on both Wasm backends. *Recommendation:* leave it out
   until a benchmark needs it; never fuse implicitly.
3. **Checked-call error value.** `int.checked_*` needs a stable error to
   compare against. *Recommendation:* fixed strings (`"integer overflow"`,
   `"division by zero"`) until the typed-errors design lands, then its named
   errors.
4. **Vector operators.** S3 forbids `+` on vectors. *Recommendation:* keep
   that for integer lanes permanently; revisit float lanes only if B6-style
   code proves unreadable.
5. **`usize` on wasm32.** 64-bit `usize` costs an `i32.wrap_i64` per
   address and wider locals. *Recommendation:* keep 64 bits (parity, one
   layout rule) and attack the cost with range proofs; measure it in the
   Direct Wasm config-arena work (ROADMAP.md:50) before reopening.
6. **ROADMAP nbody line.** Section 11.1 measures 65.2M against 70.8M on
   3db5a65. *Recommendation:* re-measure in the competitor job and drop
   "nbody at -O3" from Next actions if it confirms.
