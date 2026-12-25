# Text formatting and printing without hidden allocation

Status: partly built.

- Built: `core:format` (#151, SPEC.md "Format writer library"): integer kernels, a writer over
  caller storage and padding (F1, F2), shortest floats (F4, `core/format_float.crk`), and
  `format.Describe` with `from fields` ([derived descriptions](../reference/derived-describe.md)) in
  place of `Display` and `Debug` (F3, F7).
- Built in another form: `format.write` with a checked format string (F6, 2026-12-25). It has plain
  `{}` only (question Q5 of [syntax ergonomics](syntax-ergonomics.md)), so section 4.6 differs in its
  specifiers, and `{?}` does not exist because one trait, `Describe`, took the place of two. It also
  writes into a `Buffer(u8)`. E340 to E343 are in use; E343 is an argument that `{}` cannot write.
  SPEC.md "Format writer library" and [the reference](../reference/format-write.md) hold what is true.
- Not built: floats with a fixed number of digits or an exponent (F5) and a writer over a stream
  (F6). E344 and E345 are unused.

Written 2026-12-10 from `origin/dev` at 3db5a65. It replaces the names of the first library design,
which never reached `dev`.

Evidence rule: claims about current behaviour cite `file:line` at 3db5a65, or
name the branch. Claims about other languages carry a URL and are **unverified
(from memory, not fetched in this session)** unless stated otherwise. No number
in this document was measured; every figure is labelled *estimate* or *target*.

## 1. What exists today

- `print` is a reserved compiler intrinsic (`crank_lang/frontend/frontend.py:262`), variadic, with
  arguments joined by one space (`crank_lang/interpreter/runtime.py:933-936`, `crank_lang/backends/c/backend.py:814-819`).
  It needs no capability (`HOST-ABI.md:36`; accepted as a diagnostic channel
  only in `docs/design/design-order.md:234`, D3-5, branch `docs/design-order`).
- The printer is generated per type by each backend: `crank_lang/backends/c/backend.py:652-677`
  (C), `crank_lang/backends/direct_wasm/direct_wasm_io.py:76-104` (Direct Wasm), `crank_lang/interpreter/runtime.py:966-969`
  (interpreter). Records, enums, arrays, slices and buffers print
  structurally; `str` prints raw; `bool` prints `true`/`false`.
- Integers go through libc `printf("%lld"/"%llu")` natively
  (`runtime/c/c_runtime.h:94-96`) and through the host import `integer` on Wasm
  (`HOST-ABI.md:28`).
- Floats print as `%.9g` (f32) or `%.17g` (f64): `runtime/c/c_runtime.h:89-93`,
  `crank_lang/interpreter/runtime.py:969`, and a BigInt reimplementation of `%g` in the JS host
  (`runtime/js/wasm-runtime.mjs:2-38`) behind the `number` import (`HOST-ABI.md:29`).
  So `0.1` prints as `0.10000000000000001`: round-trip safe, not shortest.
  A NaN prints as `nan` everywhere (`SPEC.md:572-573`).
- Three formatters must agree by hand. The Wasmtime check host does not
  implement `number` at all (`docs/guides/portability.md:115-117`), and float
  formatting parity is outside the foundation corpus
  (`docs/history/foundation-execution.md:30`).
- `print` rejects error unions and anything containing one (E193,
  `SPEC.md:320-322`, `crank_lang/frontend/frontend.py:1826`) and values whose type graph reaches
  another module's private field (`SPEC.md:548-549`). So `core.text.Text`
  (`core/text.crk:8-10`) cannot be printed outside its module.
- An error is an immutable UTF-8 string (`SPEC.md:504`). `main` prints a
  returned error and exits 1 (`SPEC.md:596-597`); freestanding returns status
  1 without printing (`docs/reference/freestanding.md:27`).
- Byte output is `write_stdout` under `using IO`, wrapped by
  `core.io.write_all` (`core/io.crk:7-10`). There is no `Stream` type, no
  writer, no integer-to-bytes function and no way to format into a caller's
  buffer. String literals are deduplicated UTF-8 with byte lengths
  (`SPEC.md:631-633`); `core.utf8.validate` is the only UTF-8 routine
  (`SPEC.md:786-791`).

What is missing: formatting as a library, into caller storage, extensible to
user types, identical on four backends, and competitive with C.

## 2. Goals

| Goal | Rule in this design | Check |
| --- | --- | --- |
| Beat C, Rust, Go, Zig | No run-time format parsing, no dynamic dispatch on the hot path, two-digit integer kernel, shortest-float kernel in Crank source | Section 9 |
| Safety | Every write is bounds-checked against the scratch; no `%n`, no type/argument mismatch can compile | Reject tests, section 10 |
| Zero cost when unused | A program that does not import `core:format` emits the same artifact as before; float tables are emitted only when a float is formatted | `cmp` of emitted C and Wasm |
| Explicit allocators and capabilities | No function here takes or reaches an allocator; the only growing sink is a `ByteBuilder` the caller passes; streams are capability values passed as arguments | `crank_lang/tooling/alloc_profile.py` reports 0 allocations |
| One failure rule | Every write and `flush` returns `E!void` and is `try`d at its line. The writer keeps no sticky error | Section 4.3 |
| Qualified calls | `format.text(mut w, s)`, `Display.format(x, mut w)`; no `x.to_string()`, no `w.print()` | Trait rule, `SPEC.md:864-866` on `feat/traits-2` |
| No hidden intent in names | A name says its radix, notation and whether it can grow (`integer_hex_lower`, `float_fixed`, `byte_builder_writer`) | Review |

Non-goals: locale, grouping separators, grapheme or terminal-column width,
normalization, named or reordered arguments, run-time format strings, a
`to_string` that allocates behind the caller's back.

## 3. Module layout

Following the owner's collection layout:

| Module | Contents | Needs |
| --- | --- | --- |
| `base:format` | Digit kernels into `mut []u8`: integers in radix 2, 8, 10, 16; shortest and fixed-precision floats; UTF-8 encode of one scalar; length bounds as constants | nothing: no OS, no allocator, no capability |
| `core:format` | `Writer`, the sinks, traits `Display` and `Debug`, padding, escaping, the checked format string | `base:format`, `core:io` (`Stream`), `core:bytes/buffer` |
| `core:io` | `Stream`: the stdin/stdout/stderr and file stream capability from D3 (`core.host.Stream`, now SPEC.md "Host capability tokens"), plus today's `read_all`/`write_all` | host |

New files are written as `core/format.crk` and `core/format_digits.crk`
(the latter is the `base:format` row once files move). No existing
`core/*.crk` file moves. `base:format` imports nothing from `core:`.

## 4. Decided rules

### 4.1 Digit kernels (`base:format`)

```text
pub const U64_DECIMAL_MAX: usize = 20      // "18446744073709551615"
pub const I64_DECIMAL_MAX: usize = 20      // "-9223372036854775808"
pub const F64_SHORTEST_MAX: usize = 24     // "-2.2250738585072014e-308"
pub const F32_SHORTEST_MAX: usize = 15     // "-1.17549435e-38"

export fn integer_decimal(comptime T: Type, out: mut []u8, value: T) -> Error!usize
export fn integer_hex_lower(comptime T: Type, out: mut []u8, value: T) -> Error!usize
export fn integer_hex_upper(comptime T: Type, out: mut []u8, value: T) -> Error!usize
export fn integer_binary(comptime T: Type, out: mut []u8, value: T) -> Error!usize
export fn integer_octal(comptime T: Type, out: mut []u8, value: T) -> Error!usize
export fn float_shortest(comptime T: Type, out: mut []u8, value: T) -> Error!usize
export fn float_fixed(comptime T: Type, out: mut []u8, value: T, fraction_digits: u32) -> Error!usize
export fn float_exponent(comptime T: Type, out: mut []u8, value: T, fraction_digits: u32) -> Error!usize
export fn scalar_utf8(out: mut []u8, scalar: u32) -> Error!usize
```

- Each returns the number of bytes written at the start of `out`. Too small
  a slice fails with `output buffer full` and writes nothing. A slice of at
  least the matching `*_MAX` constant cannot fail; where the length is a
  compile-time constant the check is removed by the existing range proofs.
- Non-decimal radices print the two's-complement bits of signed values with
  no sign and no prefix. Prefixes (`0x`) are written by the caller.
- **Integers, decimal.** Count digits first (leading-zero count and a
  20-entry power-of-ten table), then write in place from the end, two digits
  per step from a 200-byte table. No reversal, no second copy. Division is by
  the constants 100 and 10^8 only. On Wasm a `u64` is first split into at
  most three base-10^8 chunks (two `i64` divisions), then each chunk is
  processed with `i32` multiply-shift; the count gate prices `i64` div/rem
  at 20 and `i32` at 12 (`ROADMAP.md:34-36`), so this is the cheapest form
  under the gate.
- **Floats, shortest.** The shortest decimal that parses back to the same
  bits, ties to even: a Schubfach-family algorithm (Dragonbox variant), which
  needs a table of 128-bit powers of ten and a 64x128-bit multiply. It is
  written in Crank source over a `mul_high_u64` helper built from four
  32-bit multiplies; a backend intrinsic replaces the helper only if the
  benchmark shows it matters (section 9). Table: 617 entries of 16 bytes,
  about 9.9 KiB (*estimate*); `f32` uses its own 78-entry, 8-byte table and
  never widens to `f64`, so `0.1f32` prints `0.1`.
- **Float notation**, one rule for both widths: let the shortest digits be
  `d1..dn` with decimal exponent `e` (value = `0.d1..dn x 10^e`). If
  `-5 <= e <= 21` print positional notation without exponent and without a
  trailing `.0` (`1`, `0.1`, `123456789012345680000`); otherwise print
  `d1.d2..dne[-]X` with no `+` and no zero padding (`1e21`, `1.5e-7`).
  Special values: `nan` (sign dropped, as `SPEC.md:573` requires), `inf`,
  `-inf`, `0`, `-0`. This is the ECMAScript `Number::toString` rule,
  chosen because its output is bounded (24 bytes) and widely tested.
- **Floats, fixed and exponent precision.** Correctly rounded, ties to even
  on the exact binary value, which is what `runtime/js/wasm-runtime.mjs:7-8` documents
  today. Exact arithmetic uses a fixed-size stack bignum (no allocation).
  `fraction_digits` above 100 fails with `format: precision too large`.
  `float_fixed` output length is bounded by 311 + `fraction_digits` bytes.
- `scalar_utf8` fails with `format: invalid scalar value` for surrogates
  (U+D800-U+DFFF) and values above U+10FFFF, the set `core.utf8.validate`
  rejects (`SPEC.md:787-788`).

### 4.2 Writer and sinks (`core:format`)

```text
pub type Writer { private ... }   // scratch: mut []u8, used: usize, sink

export fn slice_writer(scratch: mut []u8) -> Writer
export fn stream_writer(stream: mut io.Stream, scratch: mut []u8) -> Writer
export fn byte_builder_writer(target: mut ByteBuilder, scratch: mut []u8) -> Writer

export fn flush(out: mut Writer) -> Error!void
export fn written(out: ref Writer) -> []u8          // slice_writer only
export fn bytes(out: mut Writer, data: []u8) -> Error!void
export fn byte(out: mut Writer, value: u8) -> Error!void
export fn text(out: mut Writer, value: str) -> Error!void
export fn scalar(out: mut Writer, value: u32) -> Error!void
export fn repeat(out: mut Writer, value: u8, count: usize) -> Error!void
```

- `Writer` is one concrete, non-generic type. Its sink is a closed,
  private enum of three cases: none, stream, `ByteBuilder`. The sink is examined
  only when the scratch is full or at `flush`; every append is a length
  compare and a copy into the scratch. One copy of each formatting function
  exists per program, not one per sink type.
- No constructor allocates. The scratch is the caller's: a fixed array, an
  arena slice, a `FixedBuffer`. Minimum scratch for a sinked writer is 32
  bytes (`F64_SHORTEST_MAX` rounded up), checked at construction when the
  length is constant and by a failing first write otherwise; a number is
  never split across a drain.
- `slice_writer`: a full scratch fails with `output buffer full`. Bytes
  written before the failure stay; `written` returns them. Nothing is
  silently truncated.
- `stream_writer`: a full scratch is written to the stream; the stream's
  error is returned unchanged from the append that triggered the drain.
- `byte_builder_writer` is the only growing sink and its name says so. Growth
  can fail with the `ByteBuilder`'s own error (`core/byte_builder.crk:21`), at the
  `try` of the append that drains.
- **One failure rule.** Every append and `flush` is `E!void` and is `try`d
  where it is called. The writer stores no error and has no "check later"
  call. After a failed append the writer is still valid: its scratch holds
  the bytes accepted so far, and the failed item is not partially present
  when it fits in the scratch (always true for numbers and scalars).
- **Flush is checked statically.** A `Writer` has no destructor. A function
  that creates a sinked writer and neither moves it out nor calls `flush` on
  every non-error exit is rejected with E142, exactly as D3 defined it. `slice_writer` is exempt.
- A `Writer` borrows its stream or `ByteBuilder` `mut` for its whole life, so
  two writers on one stream cannot interleave. Storing that borrow in a
  record depends on the stored-views rules of D2 (E240-E245 range in
  `docs/design/design-order.md`); until they land, slice F2 ships `slice_writer`
  and `byte_builder_writer` through a writer that holds only the scratch, with an
  explicit `drain_to_byte_builder(mut w, mut target)` call.

### 4.3 Traits: display and debug

```text
pub trait Display { fn format(self: ref Self, out: mut Writer) -> Error!void }
pub trait Debug   { fn debug(self: ref Self, out: mut Writer) -> Error!void }
```

Calls are qualified through the trait, as `feat/traits-2` requires
(`SPEC.md:864-866` there): `try Display.format(point, mut w)`. Dispatch is
static and an unused impl emits no code (`SPEC.md:879-880` there).

- **One spelling for every type.** `Display.format(x, mut w)` is the way to
  write a value in its default form, for built-ins and user types alike.
  Per-type function names exist only where the caller chooses something:
  radix, precision, padding (section 4.4).
- `core:format` implements both traits for every integer type, `f32`,
  `f64`, `bool`, `str`; `core:text` implements them for `Text`. The orphan
  rule (`SPEC.md:896-899` on `feat/traits-2`) allows this: built-ins are
  implemented by the trait's module, `Text` by the type's module.
- **Display** is for people and for stable program output. There is no
  default: a type without an impl is not displayable (E223).
  - integers: decimal; floats: shortest, the notation of 4.1; `bool`:
    `true`/`false`; `str` and `Text`: the bytes, unchanged.
  - `[]u8` has no `Display`: bytes are not text. Use `format.bytes` for raw
    output or `Debug` for an escaped view.
- **Debug** is for programmers and must be unambiguous: its output for a
  scalar or string is a valid Crank literal of that value.
  - integers as Display; floats always carry `.0` or an exponent (`1.0`,
    `1e21`); `str`/`Text` quoted with the escapes of 4.5.
  - `[]T`, arrays and buffers: `[a, b, c]`; `[]u8`: a quoted, escaped
    string with `\xNN` for bytes that are not valid UTF-8.
  - records `Name { field: value, ... }`; enums `Name.Variant(payload)` or
    `Name.Variant`. This is today's structural printer shape
    (`crank_lang/backends/c/backend.py:663-677`) with the record name and braces made uniform and
    the empty `()` of payload-free variants removed.
  - `Debug` for records and enums is produced by the compiler on request,
    `impl Debug for Point = derive`, once D1's derive lands (`= derive` is
    listed as not provided at `SPEC.md:932-933` on `feat/traits-2`). It is
    never implicit, so a type that never asks pays nothing. A derive is legal
    only in the type's module, which is also the privacy rule: a type with
    private fields is debuggable outside its module only if its module says
    so (today's E206 rule, `SPEC.md:546-549`, made opt-in instead of always
    rejected).
- A `Display` or `Debug` impl must not allocate through hidden means: it
  receives only `ref Self` and `mut Writer`, and allocators are explicit
  arguments (`docs/design/memory-design.md` D3 on `docs/memory-design`), so it has
  no allocator to reach.

### 4.4 Options: explicit functions, one record

```text
pub type Align { Left, Right, Center }
pub type Padding { width: usize, align: Align, fill: u8 }

export fn integer_hex_lower(comptime T: Type, out: mut Writer, value: T) -> Error!void
// likewise integer_hex_upper, integer_binary, integer_octal
export fn integer_zero_padded(comptime T: Type, out: mut Writer, value: T, digits: usize) -> Error!void
export fn float_fixed(comptime T: Type, out: mut Writer, value: T, fraction_digits: u32) -> Error!void
export fn float_exponent(comptime T: Type, out: mut Writer, value: T, fraction_digits: u32) -> Error!void
export fn padded_text(out: mut Writer, value: str, padding: Padding) -> Error!void
export fn padded_integer(comptime T: Type, out: mut Writer, value: T, padding: Padding) -> Error!void
export fn padded_float(comptime T: Type, out: mut Writer, value: T, padding: Padding) -> Error!void
```

- Padding exists only for types whose length is known before writing
  (scalars after digit generation, `str`, `Text`). A user type is padded by
  formatting into a `slice_writer` and passing `written` to `padded_text`:
  the temporary buffer is visible in the source. There is no generic
  "format twice to measure" path.
- `fill` is one ASCII byte (a non-ASCII fill fails with
  `format: fill is not ASCII`; a literal is checked at compile time in a
  format string).

### 4.5 Unicode and UTF-8

- A writer is a byte sink. `format.bytes` writes any bytes; `format.text`
  takes `str`, which is UTF-8 by construction (`SPEC.md:631-633`), and
  `Text`, validated at construction (`core/text.crk:5-17`). Nothing is
  validated again on output and nothing is transcoded. No BOM is written or
  removed, no normalization, no locale; embedded NULs pass through
  (`SPEC.md:633`, `HOST-ABI.md:27`).
- Everything this module generates itself (digits, punctuation, escapes) is
  ASCII, so formatting valid UTF-8 values yields valid UTF-8.
- **Width counts Unicode scalar values**: the number of bytes that are not
  continuation bytes (`10xxxxxx`). Not bytes (C), not grapheme clusters, not
  terminal columns: those need Unicode tables, which would be a hidden cost
  and a versioned dependency. The count runs only when padding is requested.
- Truncation (`format.text_prefix(out, value, max_scalars)`) cuts at a scalar
  boundary, never inside an encoding.
- **Debug escapes**: `\\`, `\"`, `\n`, `\r`, `\t`, `\0`; other C0 controls and
  U+007F as `\u{XX}`; every other scalar verbatim; in `[]u8`, a byte that
  does not start a valid sequence as `\xNN`. No table lookup beyond ASCII:
  "printable" classes are deliberately not consulted.

### 4.6 Checked format strings: sugar over the builder

Built with `{}` alone; see the status at the top.

Decision: the builder calls above are the API and the only thing that exists
at run time. A format string is compile-time sugar that expands to exactly
those calls, and ships after them (slice F6).

```text
try format.write(mut w, "{}: {:>8} items, {:.2} ms, {?}\n", name, count, elapsed, state)
// expands, in the frontend, to:
//   try Display.format(name, mut w)
//   try format.text(mut w, ": ")
//   try format.padded_integer(usize, mut w, count, Padding { width: 8, align: Align.Right, fill: ' ' })
//   ...
```

- `format.write` is a compiler-known function, like `print` today
  (`crank_lang/frontend/frontend.py:262`); the language gains no general variadics and no macro
  system. The format must be a string literal (E340). The expansion is a
  block whose value is `E!void`; the first failing call returns, so the one
  `try` on the line covers a failure at that line.
- Grammar: `{}` Display; `{?}` Debug; `{:spec}` with
  `spec = [fill? align] [0] [width] [.precision] [x|X|b|o|e]`; `{{` and `}}`
  are literal braces. Arguments are positional, each used once, in order.
- Errors are compile-time: placeholder and argument counts differ (E341);
  malformed placeholder (E342); spec not valid for the argument's type, for
  example `{:x}` on `f64` or width on a user type (E343); argument type has
  no `Display`/`Debug` impl (E223, the existing traits code).
- Why not only one of the two: a builder alone is verbose for log lines; a
  format string alone needs variadics and hides which call can fail. The
  sugar costs one frontend rewrite and no backend work.

### 4.7 How errors render

- An error's Display is its message, unchanged; its Debug is the
  qualified variant name (`fs.Error.IsDirectory`): `error_message(e)` and
  `error_name(e)` of [typed errors](typed-errors-design.md). Both are static strings: rendering an error
  never allocates and cannot itself fail except through the writer.
- `E!T` has **no** `Display` or `Debug` impl; E193 stays (`SPEC.md:320-322`).
  Handle the error, then format the caught error or the value.
- `fail` takes a variant of an error enum. A dynamic message is built by the
  caller into storage the caller owns and reported through its own stream;
  error values do not carry formatted text. This keeps the failure path free
  of allocation and matches typed errors section 4.6.
- Errors produced here are ordinary error values with fixed messages:
  `output buffer full`, `format: invalid scalar value`,
  `format: precision too large`, `format: fill is not ASCII`; sink errors
  pass through unchanged. No formatting operation traps beyond the existing
  checked rules. With typed errors these become `format.Error` variants with
  the same messages.
- `main` keeps printing a returned error's message and exiting 1
  (`SPEC.md:596-597`); freestanding keeps returning 1 silently
  (`docs/reference/freestanding.md:27`).

### 4.8 `print`

`print` stays what D3-5 made it: a capability-free diagnostic channel, rejected
in freestanding builds. Its output stays byte for byte, except that floats
move to the shortest form in slice F5 (owner question 1). It is not
re-implemented on `core:format`: a program that only prints must not pull in
the library. Program output goes through a `Writer` on a `Stream`.

## 5. Comparison

All rows unverified (memory) unless marked.

| | Mechanism | Allocation | Format checking | Float default | Failure |
| --- | --- | --- | --- | --- | --- |
| C `printf` | Run-time parse of the format, varargs | none for `snprintf`; stdio buffers internally | none in the language (compiler warnings only); `%n` writes memory | `%g`: 6 digits, lossy | return count, sticky stream error flag |
| C++ `to_chars` / `std::format` | `to_chars` into caller range; `std::format` checked at compile time | `to_chars`: none; `std::format`: returns `std::string` | compile time | shortest round-trip | `errc` / exceptions |
| Rust `fmt` | `format_args!` checked at compile time; `Display`/`Debug` traits; `&mut dyn Write` | `write!` none; `format!` allocates a `String` | compile time | shortest (Grisu, Dragon fallback); Display never uses an exponent | `fmt::Error` carries no cause |
| Go `fmt` | Run-time parse, reflection, `Stringer`; `strconv.Append*` into a slice | `fmt`: interface boxing can allocate; `strconv.Append*`: none if capacity suffices | `go vet` only | `%v` shortest (Ryu-style) | `bufio.Writer` keeps a sticky error |
| Zig `std.fmt` | `comptime` format string; `format` method by convention; writer interface holding its own buffer (0.15) | none; `allocPrint` takes an allocator | compile time | shortest (Ryu-based) | error union per call |
| Odin `core:fmt` | Run-time parse over `any` and run-time type info; `bprintf` into a buffer | `tprintf`/`aprintf` use the implicit context allocator | `odin vet`-style checks only | `%v` | truncation in `bprintf` |
| Crank (this design) | Builder calls; checked literal format string as sugar; `Display`/`Debug` traits, static dispatch; concrete `Writer` over caller scratch | none; growth only through a `ByteBuilder` the caller passes | compile time (E340-E343) | shortest, bounded 24 bytes | `E!void` per call, `try` at the line, no sticky state |

Sources: C <https://en.cppreference.com/w/c/io/fprintf>; C++
<https://en.cppreference.com/w/cpp/utility/to_chars>,
<https://en.cppreference.com/w/cpp/utility/format/format>; Rust
<https://doc.rust-lang.org/std/fmt/>,
<https://doc.rust-lang.org/core/fmt/struct.Arguments.html>; Go
<https://pkg.go.dev/fmt>, <https://pkg.go.dev/strconv#AppendFloat>,
<https://pkg.go.dev/bufio#Writer>; Zig
<https://ziglang.org/documentation/master/std/#std.fmt>,
<https://ziglang.org/download/0.15.1/release-notes.html>; Odin
<https://pkg.odin-lang.org/core/fmt/>; ECMAScript number-to-string
<https://tc39.es/ecma262/#sec-numeric-types-number-tostring>; Ryu
<https://dl.acm.org/doi/10.1145/3192366.3192369>; Dragonbox
<https://github.com/jk-jeon/dragonbox>; two-digit integer conversion
<https://github.com/jeaiii/itoa>; UTF-8 well-formedness, Unicode Standard
chapter 3 <https://www.unicode.org/versions/latest/>.

What is taken and what is refused:

- From Rust: two traits, compile-time checking. Refused: `dyn Write` on every
  append (an indirect call per fragment) and an error type without a cause.
- From Zig: the buffer lives in the writer, so the hot path never leaves it;
  the format string is checked at compile time. Refused: one instantiation of
  the whole formatter per call site format.
- From Go: `Append*`-style kernels into caller storage. Refused: reflection,
  boxing, sticky writer errors (dropped by the one-failure-rule decision).
- From Odin: the module layout. Refused: the implicit context allocator
  behind `tprintf`; run-time type info.
- From C: nothing but the baseline to beat.

## 6. Interaction with other designs

| Design | Interaction |
| --- | --- |
| Memory (`docs/design/memory-design.md`, `docs/memory-design`) | D3 explicit allocators: no function here has an allocator parameter, so none can allocate. D6 one failure rule: adopted as 4.2. The freestanding profile gets `base:format` and `slice_writer`; `stream_writer` needs the hosted or bounded profile. `--memory-limit` is unaffected: formatting reserves nothing. |
| Concurrency (`docs/design/concurrency-design.md`, `docs/concurrency-design`) | A `Writer` holds an exclusive `mut` borrow, so it follows the spawn rules for `mut` places (its section 2.4): one task per writer, no shared stdout writer. Tasks format into their own scratch and hand finished slices to one owner. No lock is hidden in a stream. |
| Collections (`docs/reference/collections.md`, `feat/collections`) | `import "core:format"` binds `format`; the split of section 3 follows its base/core rule (a base module importing core is rejected, lines 180-183). Collections get `Debug` impls in their own modules: `impl(comptime T: Type) Debug for List(T) where T: Debug`. |
| Traits (`feat/traits-2`) | Needs only what is specified there: qualified trait calls, generic impls with bounds, impls for built-ins in the trait's module. `= derive` for `Debug` waits for D1's derive; until then `Debug` impls are hand-written. |
| Stdlib D3 (the first library design, never merged) | Supersedes the names of its section 4.3 (`core.fmt`, `str`, `int`) and keeps its content: scratch-backed writer, digit generation in Crank source, E142. Its `fmt-ints` benchmark is slice F1's exit. |
| Typed errors (`docs/typed-errors-design`) | 4.7. The four messages become one `format.Error` enum. |
| Handles and stored views (D2) | `Writer` storing a `mut` borrow of its sink needs D2's stored views; fallback in 4.2. |

## 7. Lowering per backend

The library is Crank source. No backend gains a formatting routine; that is
the parity argument: the same code runs four times.

- **Interpreter.** Runs the library as ordinary code. `crank_lang/interpreter/runtime.py:966-969`
  stays for `print` only. Float formatting will be slow here; the
  differential tests use a few thousand values, not millions.
- **Native C.** Digit tables are `static const` arrays; the two-digit copy
  must lower to a 2-byte load and store, not a `memcpy` call. `Writer` fields
  (scratch pointer, length, used) must live in registers across appends; this
  depends on the `mut` exclusivity work (`ROADMAP.md:47-48`) and is the
  main performance risk. `mul_high_u64` may lower to `unsigned __int128`
  if F4 shows the portable form is slower. No libc `printf` is referenced by
  `core:format`, so the freestanding build links it unchanged.
- **Clang Wasm.** Same C. The `integer` and `number` imports
  (`HOST-ABI.md:28-29`) are not imported by a module that uses only
  `core:format`, which closes the `docs/guides/portability.md:115` gap for such
  programs.
- **Direct Wasm.** Tables go in the data segment with the string literals
  (`SPEC.md:631-632`). `u64` decimal uses the 10^8 split of 4.1; two-digit
  stores are `i32.store16`; bulk appends are `memory.copy`. The 128-bit
  multiply is four `i64.mul` (no wide-arithmetic dependency).
- **All.** A program without `import "core:format"` is byte-identical to its
  build before this work.

## 8. Diagnostics: E340-E349

The registry in `docs/design/design-order.md` (branch `docs/design-order`, lines
135-147) stops at E300-E309 and is stale. The coordinator's assignment of
2026-12-10 gives text formatting **E340-E349 and W340-W349** (E310-E319 typed
errors, E320-E329 interop, E330-E339 cleanup). The registry is not edited
here; this is a note for its next revision.

| Code | Meaning |
| --- | --- |
| E340 | `format.write` format is not a string literal |
| E341 | placeholder count and argument count differ |
| E342 | malformed placeholder or unknown specifier |
| E343 | specifier not valid for the argument's type |
| E344 | writer scratch is a constant length below the 32-byte minimum |
| E345-E349 | reserved |

Reused, not duplicated: E142 (writer not flushed, D3), E193 (formatting an
error union), E206 (private field), E223 (no `Display`/`Debug` impl). No new
trap codes: run-time failures are error values (4.7).

## 9. Benchmark plan

No benchmark has been run. Programs live under `benchmarks/programs/` with
C, Rust, Go and Zig twins, each under the count gate
(`python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1
--max-count-increase 1`); native counts from `crank_lang/tooling/native_instruction_profile.py`,
Wasm counts from `tools/profiling/wasm_instruction_profile.py`. Timing is secondary.

| Program | Work | Baselines | Target (not measured) |
| --- | --- | --- | --- |
| `fmt-ints` | 10^6 `u64` from a fixed LCG, mixed magnitudes, newline separated, 4 KiB scratch, checksum of output | C `snprintf("%llu")` and a hand-written two-digit `itoa`; C++ `to_chars`; Rust `write!` and `itoa`; Go `strconv.AppendUint` and `fmt.Fprintf`; Zig `std.fmt` print; Odin `fmt.bprintf` | instructions <= 1.05x hand-written C, below every `printf`-style baseline |
| `fmt-floats` | 10^6 `f64`: one third uniform bit patterns, one third short decimals (`k/100`), one third integers | C `snprintf("%.17g")`; C++ `to_chars`; Rust `ryu` and `{}`; Go `strconv.AppendFloat(-1)`; Zig `{d}` | <= 1.10x the best shortest baseline; below `%.17g` |
| `fmt-log` | 10^5 lines: integer timestamp, level `str`, right-padded name, `float_fixed(…, 3)`, hex id | `fprintf`; `write!`; `fmt.Fprintf`; Zig print | below all four |
| `fmt-debug` | `Debug` of 10^4 nested records with strings needing escapes | Rust `{:?}`; Go `%+v`; Zig `{any}` | below all three |

Rules:

- Output equality across languages is by checksum where formats agree
  (integers, fixed precision). For shortest floats the digits must agree but
  notation differs, so each twin parses its own output back and the checksum
  is over the recovered bit patterns; a separate test checks Crank's digits
  against the reference implementation's on a fixed corpus.
- Each program reports allocations; Crank must report 0
  (`python3 crank_lang/tooling/alloc_profile.py`).
- Size: bytes added to a Wasm module by `Display.format` of one `u64`
  (target under 1 KiB, *estimate*) and of one `f64` (target under 14 KiB
  with the full table, *estimate*).
- A lost comparison is recorded with its count and cause, not tuned away by
  changing the workload.

## 10. Slice plan

| Slice | Content | Exit (measurable) |
| --- | --- | --- |
| F0 | This document; registry note for E340-E349 | merged |
| F1 | `core/format_digits.crk`: integer kernels, `scalar_utf8`, constants | every integer width at its limits and all radices identical on four backends; `fmt-ints` kernel loop <= 1.05x hand-written C by instruction count; 0 allocations |
| F2 | `core/format.crk`: `Writer`, `slice_writer`, `byte_builder_writer`, `bytes`/`text`/`byte`/`scalar`/`repeat`, padding; E344 | reject tests for E344; a program not importing the module is `cmp`-identical in emitted C and Wasm; full `fmt-ints` meets its target |
| F3 | `Display` and `Debug` for built-ins, `str`, `Text`; escapes | needs `feat/traits-2` merged; escape table test identical on four backends; `fmt-debug` with hand-written impls recorded |
| F4 | `float_shortest` for `f32`/`f64` | round-trip on 10^6 random bit patterns per width plus the boundary corpus (subnormals, powers of two and ten) on native, a 10^4 subset on the other three; digits equal the reference corpus; `fmt-floats` meets its target; decision on a `mul_high_u64` intrinsic recorded with counts |
| F5 | `float_fixed`, `float_exponent`; `print` floats move to shortest if question 1 is accepted; `number` import retired | fixed/exponent equal `%.*f`/`%.*e` of the C baseline on the corpus; golden outputs updated in one commit; `runtime/js/wasm-runtime.mjs` formatter deleted |
| F6 | `stream_writer` over `core:io` `Stream` (after D3.1) and E142; `format.write` sugar, E340-E343 | reject test per code; expansion equals the hand-written calls (identical emitted C for a fixed example); `fmt-log` meets its target |
| F7 | `Debug` derive (after D1 derive) | derived output equals the hand-written impls of F3 byte for byte |

F1, F2 and F4 need nothing that is not on `origin/dev` today. Each slice
ships differential tests on four backends and its benchmark, per the standing
rule (`ROADMAP.md:57-60`).

## 11. Risks

- `Writer` state not kept in registers on native until `mut` exclusivity
  lands: `fmt-ints` could miss 1.05x. F1's kernel exit is separate so the
  cause is visible.
- Shortest-float in a language without `u128`: the portable multiply may cost
  more than the target allows; the intrinsic is the planned answer.
- Interpreter speed of the float kernel limits differential corpus size.
- The 9.9 KiB table is large for small Wasm modules; a compressed table is a
  known size/speed trade, deferred until F4 has counts.

## 12. Open questions for the owner

1. **Do `print` floats change from `%.17g`/`%.9g` to shortest?**
   Recommendation: yes, in F5, in one commit that updates golden outputs. It
   removes three hand-synchronised formatters and the `number` host import,
   and `0.1` prints as `0.1`. Cost: every expected-output file with a float
   changes once.
2. **Module name `core:format` or D3's `core:fmt`?** Recommendation:
   `core:format`; calls read `format.text(...)`, and the abbreviation saves
   three letters at the cost of the naming rule.
3. **Float notation thresholds** (positional for `-5 <= e <= 21`).
   Recommendation: keep the ECMAScript rule as written; it bounds output at
   24 bytes and has the largest existing test corpus. The alternative
   (Rust-style, never an exponent) needs up to 327 bytes for one `f64`.
4. **A user-defined sink.** The closed sink enum covers slice, stream and
   `ByteBuilder`. Recommendation: do not open it until `dyn` lands with D1;
   then add one `dyn ByteSink` case, consulted only on drain, and measure
   that `fmt-ints` does not move.
5. **Implicit `Debug` for all types, as `print` has today?**
   Recommendation: no; opt-in derive in the type's module. It keeps privacy
   a module decision and unused types free.
