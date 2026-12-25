# Small integers: `i8`, `i16`, `u16` (design)

Status: built.

- Built: all slices (#178), SPEC.md "Integer types" and "Integer functions".

Accepted 2026-12-12 with the decisions of section 8. Line numbers refer to 99758001. This refines
slices N2 and N4 of the [numerics design](numerics-design.md) (rules W1 to W5, C3) and item F11 of
the [checklist](../status/completeness.md); where the two differ, section 8 decides.

**probe** means a small program run with the compiler at 99758001. **prototype**
means the same compiler in a scratch copy with the three types added to the
lists of section 3; it was thrown away. **estimate** means not measured.

## 1. Today

| Area | Behaviour | Evidence |
| --- | --- | --- |
| The types | `let a: i16 = 5` is E102, "Unknown type i16"; so is `isize` | probe; crank_lang/frontend/frontend.py:247 |
| Half known | `ptr.size_of(u16)` is 2 and `ptr.size_of(isize)` is 8 | probe; crank_lang/frontend/frontend.py:413-431 |
| C records | A `u16` field of an `extern "C" type` can be declared but not used: `len: 513` is E103, `513 as u16` is E102, `p.len as i32` is E103 | probe; crank_lang/frontend/c_interop.py:23 |
| **Bug** | `p.len == q.len` on such a field passes the checker, then stops with the internal error I001 | probe |
| Width | `u8` 200 + 100 traps integer_overflow. There is no promotion to `i32`, and `u8 + i32` is E103 | probe; crank_lang/backends/shared/backend_ops.py:122-143 |
| Shifts | The count has the type of the left side and must be in 0..7 for `u8` (R007) | probe; crank_lang/backends/shared/backend_ops.py:140 |
| Casts | `as` keeps the value or traps integer_overflow; `-1 as u64` traps | probe; crank_lang/backends/shared/backend_ops.py:147-165 |
| Wrapping | Bare `wrapping_add` takes every integer, bare `wrapping_mul` only `u64`; `base:wrapping` has only `sum` | probe; crank_lang/frontend/frontend.py:259, 4563-4575; base/wrapping.crk |
| `int.*` | Only `i32 i64 u32 u64`; `u8` and `usize` are E380. SPEC.md does not mention `int.*` at all | probe; crank_lang/frontend/frontend.py:347 |
| Constants | `const M: i32 = -2147483648` is E706, because the 2147483648 is checked before the minus; `let` accepts it | probe; crank_lang/frontend/frontend.py:781, 808 |
| Bytes | `load_u32_le` and `load_u64_le` read; there is no 16-bit read, no write, no big-endian name. `int.byte_swap(load_u32_le(b, 0))` works. A `[]u32` is not a `[]u8` (E103) | probe; crank_lang/frontend/frontend.py:4582-4588 |
| Library | `core:parse` and `core:sort` have one `impl` per integer type; `core:format` takes `u64` and `i64` | core/parse.crk:34-54; core/sort.crk:8-13; core/format.crk:151-157 |
| C calls | `u8` and `usize` parameters are E210 | probe; crank_lang/frontend/frontend.py:5069; crank_lang/frontend/c_interop.py:84 |

## 2. What the prototype showed

With all needed lists extended, the interpreter, native, Clang Wasm and Direct
Wasm printed the same result for: records, arrays, slices, buffers, an arena
over a byte array, enum payloads, `!i16`, function values, generics, constants,
tables, `match`, range loops, indexing, float casts, `Cell(i16)` and a
`key_map` with `i16` keys. All 65,536 pairs of `i8` operands gave the exact
result for `+ - * / % <<` on the three compiled backends wherever it fits (`%`
without -128 on the left), and seven overflow edges trapped R002 on all four. On
native, a C function took and returned a record with `u8 u16 i16 i8` fields.

A half-done change is dangerous. With only the lists that fail loudly extended:

- Direct Wasm read a 16-bit field with a 4-byte load: `-5 -300` printed as
  `-19595269 -327980` (crank_lang/backends/direct_wasm/direct_wasm_memory.py:43, 48).
- Direct Wasm let `5000 << 4` through as an `i16` of 80000, with no trap
  (crank_lang/backends/direct_wasm/wasm_numeric.py:150-157).
- `wrapping_add` on `i16` trapped in the interpreter (crank_lang/interpreter/runtime.py:24) and gave
  an invalid module on Direct Wasm (crank_lang/backends/direct_wasm/direct_wasm.py:1107).
- `const A: i16 = 300 >> 20` was accepted, while the same shift at run time is
  a trap (crank_lang/frontend/frontend.py:795).
- With `int.*` opened to narrow types, `int.leading_zeros` of a `u16` 1 gave 31
  on the compiled backends and 15 in the interpreter; `int.wrapping_mul` of two
  `u16` 65535 gave 4294836225 on Direct Wasm instead of 1.

## 3. Every place that names the integer types

Found with a search for lines naming three or more types, plus every test on a
single type name and every `int(name[1:])`. `(all)` marks the lists that
already hold the narrow names.

| If it is missed | Places |
| --- | --- |
| Wrong result or invalid code | crank_lang/backends/direct_wasm/direct_wasm_memory.py:43, 48 (load, store); crank_lang/backends/direct_wasm/wasm_numeric.py:150, 173 (left shift); crank_lang/backends/direct_wasm/direct_wasm.py:1107-1108 (wrapping add); crank_lang/interpreter/runtime.py:24 (wrapping width); crank_lang/frontend/frontend.py:795 (constant shift); crank_lang/backends/direct_wasm/direct_wasm.py:823, 909 (`int.*` width); crank_lang/backends/c/backend.py:1292-1296 (bit counts) |
| Refused, or stops with an error | crank_lang/frontend/frontend.py:247, 259, 347, 5069; crank_lang/backends/shared/backend_ops.py:108; crank_lang/backends/shared/backend_layouts.py:121-124; crank_lang/backends/direct_wasm/wasm_abi.py:33; crank_lang/backends/shared/backend_cleanup.py:150; crank_lang/backends/c/backend.py:68 and 3147 (exports, B001); crank_lang/frontend/c_interop.py:84; runtime/js/wasm-values.mjs:4-10; crank_lang/frontend/closures_escaping.py:54 |
| Correct but slower | crank_lang/backends/direct_wasm/direct_wasm.py:773, 814 (dropped checks); crank_lang/ir/loop_accumulators.py:24; crank_lang/incremental/semantic_identity.py:153 (cache reuse); crank_lang/backends/direct_wasm/wasm_numeric.py:247 (64-bit path); crank_lang/backends/c/backend.py:79 (falls back to 64 bits) |
| Nothing to do, but a copy of the list | crank_lang/frontend/frontend.py:413 (all), 427 (all), 430 (all); crank_lang/frontend/range_loops.py:22 (all); crank_lang/backends/c/native_freestanding.py:27 (all); crank_lang/backends/c/backend.py:172 (all), 1135, 2334, 2547; crank_lang/frontend/c_interop.py:24 (all); crank_lang/backends/direct_wasm/direct_wasm_memory.py:209; crank_lang/ir/call_count_sums.py:12; crank_lang/interpreter/runtime.py:133 |
| Width taken from the name | crank_lang/frontend/frontend.py:289, 3834, 4524, 4558; crank_lang/backends/shared/backend_ops.py:110; crank_lang/ir/ir.py:35; crank_lang/interpreter/runtime.py:333, 989, 1099, 1173; crank_lang/backends/c/backend.py:1287, 3254 |
| Tests that expect a refusal | tests/test_backend_ops.py:137; tests/test_wasm_numeric.py:280; tests/test_native_c_interop.py:89; tests/test_c_buffer_interop.py:102 |
| Fuzzer | tools/checks/fuzz_differential.py:26-46, 393, 468-469, 529 |

That is about 50 places in 19 files. The `else 32` at crank_lang/backends/direct_wasm/direct_wasm.py:823 and 909
would also treat `usize` as 32 bits. **Proposal: one table**, a new
`integer_types.py` without imports from the compiler, one row per type
(the 32- and 64-bit types and `usize` follow the same way):

| name | bits | signed | C name | public C name | Wasm value | Wasm load | Wasm store | struct |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `i8` | 8 | yes | `uni_i8` | `int8_t` | i32 | `i32.load8_s` | `i32.store8` | `b` |
| `u8` | 8 | no | `uni_u8` | `uint8_t` | i32 | `i32.load8_u` | `i32.store8` | `B` |
| `i16` | 16 | yes | `uni_i16` | `int16_t` | i32 | `i32.load16_s` | `i32.store16` | `h` |
| `u16` | 16 | no | `uni_u16` | `uint16_t` | i32 | `i32.load16_u` | `i32.store16` | `H` |

Every list above reads this table, or is a named subset with a comment saying
why. A unit test fails on a line that names three integer types outside the
table, and another compares `runtime/js/wasm-values.mjs`, which cannot import Python.

## 4. Rules

**S1. Three types, own width.** `i8`, `i16`, `u16` behave as `u8` does:
arithmetic is checked at the type's own width, mixed types are E103, and
widening is written `as`. No promotion to `i32`: C's silent promotion is what
lets an overflow go unseen until the store.

```crank
fn average(a: i16, b: i16) -> i16 {
    return ((a as i32 + b as i32) / 2) as i16   // a + b alone may trap
}
```

**S2. Literals** take the type they meet: `let a: i16 = -300`, `a + 1`, an array
element, an argument. A literal outside the type is E103. A bare number is still
`i32` and `'a'` still `u8`. The lowest value of a type is also a valid constant
(fixes the E706 of section 1 for every width).

**S3. Casts** with `as` keep the value or trap R002, between any two numeric
types. `int.truncate(T, x)` is new and keeps the low bits instead. T must not be
wider than the type of `x` (E380), so the sign question never comes up.

```crank
let low = int.truncate(u8, word)        // 0x1234 gives 0x34
let bits = int.truncate(u16, sample)    // i16 -1 gives 65535
```

**S4. Shifts.** The count has the type of the value and must be in 0..7 or
0..15, else R007. `<<` traps when a bit is lost; `>>` keeps the sign for `i8` and
`i16`. Constants use the same width (E706).

**S5. Comparison** needs equal types, signed for `i8` and `i16`.

**S6. `int.*` takes every integer**, so also `u8` and `usize`: wrapping,
saturating, checked, rotate, bit counts, floor division, `byte_swap`,
`min_value`, `max_value`. Bit counts are at the type's width:
`int.leading_zeros` of a `u16` 1 is 15. `byte_swap` of 8 bits is E380, as it
would do nothing. `mul_wide` and `add_carry` stay `u32` and `u64`: narrow types
just widen. The helper `base:wrapping` is gone: `base:atomic` calls `int.wrapping_add`.

**S7. `match`, constants, loops, indexing** follow from the range table.
`match` on an `i8` is complete with `-128..=-1`, `0`, `1..=127`; `0..=200` is E701
(both prototype). `for i in 0..n` counts in the type of `n`. Any integer may
index; a negative index traps index_out_of_bounds. Index checks are dropped by proof for
`usize` only (crank_lang/ir/bounds_facts.py:44), so a hot loop should still count in `usize`.

**S8. Layout.** A value takes its width, aligned to its width, wherever it is
stored. `{ i8, i16, u8, u16, i32 }` is 12 bytes (prototype, module.layouts.json).

**S9. Bytes.** Four functions in `core:bytes` replace a list of per-type names:

```crank
let length = bytes.read_le(u16, packet, 1)
let port = bytes.read_be(u16, packet, 2)
let sample = bytes.read_le(i16, audio, at)
bytes.write_be(u16, mut packet, 2, 8080)
```

T is an integer of 16, 32 or 64 bits. `at` may be unaligned; the access traps index_out_of_bounds
unless all bytes are inside. A `[]i16` is never seen as a `[]u8`, since its
byte order would depend on the machine.

**S10. Text.** `print` works. `core:parse` and `core:sort` get three impls each.
`core:format` is unchanged: `format.decimal_i64(mut w, x as i64)`.

**S11. C.** `u8 i8 u16 i16 usize` become parameters, results and slice elements
of `extern "C"`, as `uint8_t` to `int16_t` and `size_t`. Narrow record fields can
be given and read. `bool` stays a record field only.

**S12. Atomics: in.** `atomic.AtomicCell(i16)` gave the same result on all four
backends (prototype); it costs one entry in crank_lang/frontend/frontend.py:259.

**S13. Map keys.** A `keypolicy` over a narrow type works with no change. There
is no built-in hash for integers today and none is added. A negative key must
not be cast to `u64` (it traps): write `int.truncate(u64, k as i64)`.

### Still refused

- `isize`, 128-bit integers and bit-width types such as `u4` or `u24`.
- Any conversion without `as`, also a widening one.
- A view of a `[]i16` as bytes, packed records and bit fields: use S9.
- `~x`: not in the grammar today (E001). Write `x ^ int.max_value(u16)`.

## 5. The four backends

| Backend | Change |
| --- | --- |
| Interpreter | Ranges come from the table (crank_lang/interpreter/runtime.py:333 is already generic) |
| Native C, Clang Wasm | `__builtin_*_overflow` into a narrow result works as it is. Two traps: `uint16_t * uint16_t` promotes to `int` and overflows it, which is undefined (clang -fsanitize=undefined reports 65535 * 65535), so wrapping multiply must go through `uni_u32` (crank_lang/backends/c/backend.py:1332); and `__builtin_clz` counts 32 bits, so subtract 32 - width |
| Direct Wasm | Values live in an i32 that is always sign- or zero-extended. Loads extend by themselves. After `+ - * <<` on a signed type, compare with `i32.extend8_s` or `i32.extend16_s` of the result (opcodes known, crank_lang/backends/direct_wasm/wasm_binary.py:147). Wrapping forms end in an extend or a mask |

Checked `+` on `i16` in Direct Wasm is 19 instructions through today's 64-bit
path and 11 with the sign-extend check; `u8` is 10 and `i32` is 17 (counted from
crank_lang/backends/direct_wasm/wasm_numeric.py). A `u16` product needs all 32 bits, so it needs an unsigned compare.

Instructions for one loop of checked arithmetic over a 16-element array
(prototype; Wasm per round, native for the whole run of 1000 rounds):

| Type | Direct Wasm | Clang Wasm | Native |
| --- | --- | --- | --- |
| `i32` | 1608 | 494 | 4,212,267 |
| `u8` (works today) | 1208 | 460 | 4,419,464 |
| `i8` | 1256 | 460 | 4,419,985 |
| `i16` | 1320 | 494 | 4,434,958 |
| `u16` | 1320 | 494 | 4,451,969 |

Native pays about 5% over `i32`, the same as `u8` today. Narrow types save
memory, not instructions; locals and counters should stay `i32` or `usize`.

**Cost when unused.** Direct Wasm was byte-identical for `hash-mix`, `sort` and
`fmt-mixed`. Native and Clang Wasm were identical for `hash-mix` and `sort` once
debug data was stripped: the new typedefs and layout asserts move line numbers.

**Waste to fix.** `(a & 255) as u8` keeps its range check on Direct Wasm (probe):
`value_range` does not know `&` (crank_lang/backends/direct_wasm/direct_wasm.py:775-800). Teach it a literal mask.

## 6. Do other types have similar gaps?

- **`usize` and `u8`**: yes. No `int.*` and no C call; S6 and S11 close both.
- **`u32`**: no gap found. Bare `wrapping_mul` refuses it, `int.wrapping_mul` does not.
- **`f32` and `f64`**: `f32_to_bits` has no inverse, so a float cannot be built from
  bytes. That belongs to slice N3 of docs/design/numerics-design.md.
- **`isize`**: named in five lists but not a type. Dropped, decision 1.

## 7. Slices, in build order

| Slice | Content | Done when | Size (estimate: changed lines without tests) |
| --- | --- | --- | --- |
| 0 | `integer_types.py`; all lists of section 3 read it; constant minimum (S2); no new type | Emitted C and both Wasm modules are byte-identical for the benchmark programs; the list-guard test fails when a list is added by hand; `const M: i32 = -2147483648` is a pass fixture | 300 |
| 1 | `i8 i16 u16` in the language, all four backends, exports, atomics; C record fields usable; SPEC.md | Pass, reject and trap fixtures for S1-S8 and S12 on four backends; every pair of `i8` operands for each operator, and edge values for 16 bits, against Python integers; fuzzer draws the new types; the I001 program compiles | 350 |
| 2 | `int.*` on every integer, `int.truncate`, mask facts; SPEC.md section for `int.*` | Each operation at the edge values of each type on four backends; emitted C clean under `-fsanitize=undefined`; `int.truncate` emits no check | 250 |
| 3 | `bytes.read_le/be`, `write_le/be`; parse and sort impls | Every offset around the end of a slice traps or not as stated; `read_be` has one bounds check, no loop and no call; `packets` benchmark rewritten with it, count not above today | 250 |
| 4 | C calls (S11) | A C file compiled by Clang and one by GCC agree on edge values in both directions; header check passes | 120 |

Slice 1 must not land in parts: section 2 shows why. Slices 2, 3 and 4 need
only slice 1 and can go in any order.

**Gates.** `tools/bench/bench_changed.py --max-count-increase 1` and the 0.1% Cachegrind gate
(docs/guides/ci.md:207-262) as usual. New in slice 1: the loop of section 5 for each
type. Direct Wasm must stay at or below `i32`, native within 1% of `u8`.

**Other languages** (from memory). Rust, Zig, Go and Odin have all three types
without promotion to `int`. Zig widens silently; Crank does not. Rust's `as` cuts
bits silently, which is why cutting has its own name here.

## 8. Decisions (2026-12-12)

1. **No `isize`.** A signed count is `i64`, and `usize` is 64 bits on every target,
   so `isize` would be a second name for `i64`. It is dropped from the five lists;
   `ptr.size_of(isize)` is an error.
2. **`int.truncate` is part of this work**, in slice 2. Without it every cut to
   16 bits is a mask, a cast and, on Direct Wasm, a dead check.
3. **Byte access is generic (S9)**, not one name per type. Four names cover six
   types instead of 24 names. `load_u32_le` and `load_u64_le` are gone: `load_little_endian(data, u32, at)`.
4. **No range check on narrow results coming back from C**, unlike W5 of
   docs/design/numerics-design.md. Calls go through a C prototype, and Clang extends
   the result itself (probe, x86-64: `movzwl %ax, %eax` after the call), so a check
   could never fail.
5. **Output stays byte-identical in slice 1 for programs without small integers**:
   a typedef and its assert are emitted only for types the program uses, since new
   typedefs would change the debug line numbers of every program.
6. **No packed records** until a C header needs one. S9 covers files and network
   data, and an imported C record can be copied in C.
