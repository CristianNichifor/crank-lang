# Explicit SIMD, first slice

Status: built.

- Built: `base:simd` with the ten shapes below on all four backends (#242), and later packed
  lowering and the prices of [Wasm
  instructions](../../tools/profiling/simd_pricing_probe/pricing.md): SPEC.md "Explicit SIMD".
  Packed code is the default on supported hosted targets since #267, with `--scalar` as the switch;
  section 5 had proposed other switches.

Proposal of 2026-12-18, with pricing evidence added after #235. It refines [numerics design,
sections 7–8 and 12](numerics-design.md#7-simd).

## 1. Type and representation

The proposed surface is `import "base:simd"` and `simd.Vector(T, N)`, with
`T: Type` and `N: usize` known at compile time. The lane shapes in this
slice are exactly these ten, grouped by width.

| Element `T` | Lane count `N` |
| --- | ---: |
| `i8`, `u8` | 16 |
| `i16`, `u16` | 8 |
| `i32`, `u32`, `f32` | 4 |
| `i64`, `u64`, `f64` | 2 |

Every shape has size 16 bytes and alignment 16 bytes on every backend.
Lane 0 comes first in memory, then each lane in increasing index order
using the existing scalar representation of its element. Nominal identity
includes both `T` and `N`, so equal-size shapes with different lane types
remain distinct. `bool`, `usize`, nominal numeric tokens, distinct types,
other element types and all other lane counts are invalid (E385).

A vector is copyable and contains no references, owners, or capability.
It can be a local, a parameter or result of a Crank function, a record field,
an array or buffer element, or a generic data argument. Ordinary record,
array and buffer layout and lifetime checks apply. Reading a lane or
converting to an array copies values. Storage for the operation itself
requires no allocator. Allocating a container of vectors follows its existing
explicit-allocator rules. Foreign signatures and host-visible exports reject
vectors, including those nested inside a record, array or view (E389).
Ordinary imported Crank functions can use them in their signatures.

**Proposed implementation.** SPEC.md, "Concrete generic data", currently
admits type parameters only. General integer data parameters remain a
separate language design. Register `base:simd` as a compiler-provided
freestanding module, using the `COMPILER_MODULES` registry and the same
reserved internal-symbol convention as `base:ptr` and `base:c`.

- Before namespace binding, retain the two type-application operands with
  enough syntax to distinguish a lane-count expression from a type once the
  member resolves. The compiler-known `Vector` member accepts a bounded affine
  comptime integer expression in the second position, using the array-length
  machinery. Ordinary user-defined data applications retain type-only
  arguments (E130). Resolve module aliases and imported constants through the
  existing loader. A user module may still have its own generic `Vector`
  with type arguments.
- After binding, represent a symbolic SIMD application as
  `Ty("@simd.Vector", elem=T, size=N)` with an empty `args` tuple. The
  existing affine size substitution and direct type/count inference routes
  handle generic functions. Shape validation occurs when `T` and `N` are
  concrete, including in unused concrete declarations. `Vector(T, N)`
  in a generic function is permitted to defer the shape check until
  specialization, as other type-dependent operations do.
- Intern each concrete `(T, N)` as a generated nominal record using the
  existing generic data instance machinery. Its sole compiler-private field
  is an aligned `[N]T` array (`align(16)`). Keep vector shape metadata on the
  record declaration and use it to identify the canonical type, display
  `simd.Vector(T, N)`, infer arguments and reject boundary types. Distinct
  shapes have distinct instances even though each occupies 16 bytes. The
  private field is unavailable to source construction, projection or direct
  indexing. Existing record and array backends then provide the layout,
  copying, aggregate calling convention and containing-type support.

Relevant code paths include `Parser.typ`, `type_operand`, `Checker.substitute`,
`Checker.infer_comptime`, `GenericData` and `frontend/modules.py` for type
identity and inference. For storage and boundary checks, see
`frontend/field_alignment.py`, `BackendLayouts` and `frontend/c_interop.py`. Use a single
concrete representation in all four backends.

## 2. First operations

The signatures below describe the proposed calls. They are design notation.
`Vector` abbreviates `simd.Vector(T, N)` in this table only.

| Call | Argument types and result | Semantics |
| --- | --- | --- |
| `simd.splat(T, N, x)` | `x: T`, returns `Vector` | Set every lane to `x`. The shape must be explicit. |
| `simd.from_array(a)` | `a: [N]T`, returns `Vector` | Copy lanes in index order and infer shape from the fixed array. |
| `simd.to_array(v)` | `v: Vector`, returns `[N]T` | Copy lanes in index order into a fixed array. |
| `simd.extract(v, lane)` | `v: Vector`, `lane: usize`, returns `T` | Copy lane at the compile-time index. |
| `simd.replace(v, lane, x)` | `v: Vector`, `lane: usize`, `x: T`, returns `Vector` | Copy `v` with one lane replaced. The original value remains usable. |
| `simd.wrapping_add(a, b)` | two integer `Vector` values of the same shape, returns `Vector` | Add corresponding lanes modulo their bit width, including signed lanes. |
| `a == b`, `a != b` | same-shape vectors, returns `bool` | Whole-value comparison by scalar equality of every lane. `!=` is its complement. Float NaN is unequal to itself and positive and negative zero compare equal, as in scalar operations. |

Scalar literals follow existing expected-type rules. The two lane-access
calls require `0 <= lane < N` known at compile time, including after
specialization. Conversion, extraction and replacement preserve the existing
scalar bit representation. All calls are infallible for admitted inputs.
Vector arithmetic uses qualified calls exclusively.

For this initial slice, floating lanes can be constructed, copied and
compared. Floating arithmetic, masks and lane comparisons, memory load/store,
remaining integer operations, shuffles, reductions and 256-bit shapes
retain the larger numerics design and follow in subsequent slices.

### Diagnostics

Use the existing numerics diagnostic allocation. The implementation that
introduces E389 must include it in the diagnostic registry with the other
vector codes, as assigned in numerics section 13.

| Code | Expected rejection |
| --- | --- |
| E385 | Invalid `Vector(T, N)` shape or lane type, including a fixed array of an unsupported shape used by `from_array`. |
| E386 | Nonconstant or out-of-range lane index in `extract` or `replace`. |
| E387 | An operation unsupported for the element type, such as `wrapping_add` on float vectors or a vector arithmetic operator. |
| E388 | Vector operands have different shapes, including signed versus unsigned lanes of the same width. |
| E389 | A vector occurs directly or within a composite foreign or host-visible export signature. |

Retain ordinary checks for arity (E108), non-array arguments to `from_array`
and wrong scalar argument types (E103), unknown names or inaccessible fields,
and generic-data integer parameters (E130). A vector cannot be forged via a
record literal or a cast from another shape. Unimplemented SIMD calls are
absent from the initial module surface.

## 3. Backend proposal

| Backend | Representation and operation lowering |
| --- | --- |
| Interpreter | Use existing aggregate and array value copying. Apply the scalar integer wrapping operation independently to each lane, including signed overflow. |
| Native C | Keep the 16-byte aligned aggregate ABI. Inside an operation use a private Clang `vector_size(16)` type for arithmetic. Transfer between storage and that type by defined byte copying or typed lane initialization. Use unsigned lanes for signed wrapping addition and preserve the resulting bits. Native x86-64 and arm64 should demonstrate hardware vectors. Other targets may scalarize. |
| Clang Wasm | Same storage and lowering. When a reachable explicit vector operation uses SIMD, pass `-msimd128` only to Wasm compilation and linking. The proposed `--wasm-simd off` path uses scalar lane code. Absence of vector operations leaves the baseline flags and emitted code unchanged. |
| Direct Wasm | Start with the existing aggregate ABI (`wasm_abi.is_aggregate`, caller snapshots and hidden result pointer). Operate on aligned 16-byte storage with scalar lane loads, wrapping addition and stores. Reuse the same storage and ABI later for v128 operations. |

This would deliver numerics S1 and S2 together as the first public vector
slice. The later S3 implementation should use real v128 operations in
Direct Wasm while preserving the aggregate storage/ABI and scalar fallback.
Changing to a new v128 function ABI is unnecessary for that milestone.

The proposed Wasm switch controls whether SIMD opcodes are emitted. Native
flags and semantics remain independent of it. A binary containing SIMD128
must expose the feature requirement to its host, and the disabled fallback
must run without SIMD support. The existing `module.json` is a flat export
map consumed by the linker, CLI, profiling tools and playground. The
proposal in section 5 uses separate feature metadata instead of adding a
pseudo-export. Build facts and artifact/cache identities must record the
selected feature configuration. The switch and metadata form await approval.
Relaxed SIMD is excluded.

### Wasm instruction pricing

PR #235 landed the standard SIMD128 binary decoder in the
[execution-count profiler](../../tools/profiling/wasm_instruction_profile.py).
Its tests cover immediate decoding, opcode coverage against engine validation,
and refusal to instrument unpriced instructions even in unreachable code.
The [simd-v2 model](../../tools/profiling/simd_pricing_probe/pricing.md)
covers 100 packed opcodes by default. The older 74-opcode schedule remains
available as `simd-v1`. The profiler decoder is independent of Direct Wasm
lowering. Compare runs with the same schedule.

Supported hosted native and core Direct Wasm builds use SIMD by default.
Use `--scalar` for portable lane lowering. Both modes retain the aggregate
ABI and flat export manifest.

- Direct Wasm supports hosted core modules without WASI. Integer operations
  across all eight shapes use SIMD128. The independent internal option
  `experimental_float_v128=True` selects SIMD128 for both float shapes.
  Float comparisons use lane-wise inequality and reduce the mismatch mask
  with `v128.any_true`, preserving NaN and signed-zero equality rules.
  The same shape-specific options enable packed per-lane `equal`, `less`
  and `less_equal`, which collect bits in lane order, and `select`, which
  copies lane bits through `v128.bitselect`. Unsigned 64-bit ordering biases
  both operands by their sign bit before the packed comparison. The float
  option also lowers `reduce_add` with the adjacent-pair tree and
  `reduce_min` and `reduce_max` with the source-order fold. Packed helpers load a four-byte mask word,
  clip unused bits and return the same compact ABI. Boolean combinations
  use vector bitwise operations. Counting uses `i32.popcnt` on the
  extracted clipped word. The additional comparison, bitmask and vector
  bitwise instructions require `simd-v2` for profiling.
  Modules that emit vector instructions declare `+simd128` in the
  `target_features` custom section. For a SIMD build, `build.json`,
  when requested, records both the option and actual SIMD128 use.
- [Hosted native Clang builds](../reference/simd-int.md#native-integer-simd)
  support `--target native --native-simd` on x86-64 and AArch64 for integer
  wrapping addition, subtraction and multiplication. They also support
  [floating-point arithmetic](../reference/simd-float.md#native-floating-point-simd)
  and whole-vector and mask comparisons on all ten shapes.
  The [CLI test](../../tests/test_simd_cli.py) checks execution and cache
  separation. The [archive tests](../../tests/test_simd_native.py) use
  individual internal switches to isolate the operations against C oracles.

The [integer and float probe](../../tests/test_simd_v128_probe.py) executes both Wasm
variants in Node and checks the decoded inventory against LLVM disassembly.
The [review table](../../tools/profiling/simd_pricing_probe/candidate-prices.tsv)
covers the 41 C probe opcodes below plus `i8x16.extract_lane_s`,
`i16x8.extract_lane_s`, `f32x4.extract_lane` and `f64x2.extract_lane`
from Direct Wasm. The [narrow checksum](../../benchmarks/simd-checksum/README.md)
adds six more instructions from Clang Wasm. Run
`python3 tools/profiling/simd_pricing_probe/run.py --include-narrow` on Linux
to collect all three inventories together. All 51 prices remain experimental.
The default profiler rejects unpriced SIMD instructions.

An isolated C probe on Linux x86-64 with Clang and LLVM 22.1.8 and Node 25.1.0
modeled the proposed aligned aggregate and operations for all ten shapes,
plus three ordinary scalar loops. The 81 functions used runtime inputs.
Debug and release builds (`-O0` and `-O2`) with `-msimd128` contained 41
distinct standard SIMD subopcodes between them. The profiler decoder and
LLVM disassembly agreed on the static instruction inventory. Both builds
were rejected for unpriced instructions. The builds without `-msimd128`
contained zero SIMD instructions and the profiler accepted them for
instrumentation. All four validated in Node and passed representative
wrapping, replacement and extraction, signed-zero and NaN equality checks.

The module-wide SIMD flag also lets Clang vectorize ordinary scalar code.
Of the 41 distinct subopcodes, 39 appeared in explicit vector operations
and two (`f32x4.div`, `f64x2.div`) appeared only in scalar division loops.
Disabling Clang's loop and SLP vectorization in the same release probe
removed all 12 static SIMD occurrences from those ordinary loops. It also
increased static explicit SIMD occurrences from 208 to 314, because equality
reductions used individual lane extraction instead of `v128.any_true`.
These are encoded instruction counts from representative C functions on one
toolchain. Executed counts, Crank code generation, native lowering and
platform parity still require their own evidence.

Retain normal optimization for modules that enable SIMD and review all
standard opcodes they emit, including those from automatic vectorization.
The candidate pricing policy is to price ordinary vector primitives
consistently with ordinary scalar instructions, and to review the sum of
existing per-lane scalar prices for expensive operations such as floating-point
division. The estimates in numerics section 8 and this policy require
owner approval. Actual approved prices belong in the explicit opcode table.
These are guest-instruction model weights. Hardware latency and throughput
vary by machine and require separate measurements.

## 4. Acceptance

The following proof is required for the first public implementation after
the choices in section 5 are settled. The roadmap standing rules and existing
gates apply to each slice, including preparatory compiler work.

- Add a focused differential Crank fixture covering all ten shapes, inferred
  and explicit generic uses, type/module aliases, copies through calls and
  results, nested record/array/buffer storage, and value equality. Include
  signed and unsigned wrap at the lane boundaries, replacement of each lane
  at least once, float positive/negative zero, NaN equality and preserved
  scalar conversion bits. Check the same results on interpreter, native,
  Clang Wasm and Direct Wasm. Exercise both settings of the proposed Wasm
  switch when available and keep the normal hosted/freestanding rules.
- Add focused rejection cases for each E385–E389, including unused concrete
  declarations, invalid lanes hidden in a generic, mixed shapes, a public
  foreign aggregate containing a vector and a forged private field. Check
  that ordinary generic-data rejection remains intact.
- Use existing layout manifests and C layout assertions to prove size and
  alignment 16, including an embedding record and an array/buffer element
  stride. Verify the same behavior on x86-64 and arm64 and on Linux, macOS
  and Windows in platform CI, with actual executed cases as evidence.
- Add a runtime-input vector-add benchmark with a scalar observable checksum
  equal on all four backends. Demonstrate native x86-64 and arm64 vector
  instructions and Clang Wasm SIMD opcodes on that fixture by inspecting the
  emitted code. The SIMD-disabled and Direct fallback builds must give the
  same checksum. This is a feature benchmark under the existing count gate.
  Broader competitive throughput optimization belongs to phase A.
- Before enabling SIMD emission, inventory every standard SIMD opcode in
  actual Crank-emitted debug and release Wasm on the supported CI toolchains,
  including ordinary code in a SIMD-enabled module. Cover Clang Wasm and
  the later Direct Wasm lowering. Compare decoder results with disassembly
  and engine validation. The C probe's 41-opcode set is an initial inventory
  and further compiler outputs may require additional reviewed prices.
- Require an explicitly approved price for every emitted SIMD opcode,
  including price 1. Keep unknown, unsupported, relaxed and unpriced
  instruction rejection, including in dead code. Preserve existing scalar
  weights and thresholds. Add focused profiler checks for the approved
  prices and classes, including repeated execution of priced instructions
  with known results and exact raw and weighted counts. Run the existing
  differential and count-gate checks before enabling emission.
- A program with no reachable SIMD operations must keep its emitted C and
  Wasm behavior and instruction counts unchanged, with no added vector
  helper or feature flag. Check emitted artifact identity for an unaffected
  program and unused module import. The existing per-change count-gate and
  correctness workflows remain in force, with zero new perf-debt rows or
  platform gaps.

A2 still needs the remaining operations, mask semantics and later slices
from the [numerics plan](numerics-design.md#12-slice-plan). The proposed
first release does not close F24. Completion of phase A2 is recorded only
when the agreed vector scope has four-backend evidence.

## 5. Owner decisions before implementation

| Choice | Recommendation | Alternative |
| --- | --- | --- |
| Type mechanism | Approve the compiler-known family and private aggregate elaboration in section 1. It preserves `Vector(T, N)` while retaining the current generic-data boundary. | Design and implement bounded integer generic data parameters first, then use an ordinary `base:simd` generic record. This introduces a wider language feature and has a larger dependency surface. |
| First release and A2 exit | Approve the operations in section 2 as the first slice, with Direct Wasm scalar fallback in the same release. Require real v128 Direct Wasm as a subsequent part of A2. | Require v128 lowering in the first public SIMD release, or accept scalar Direct Wasm indefinitely. |
| Wasm feature selection | Approve `--wasm-simd off` for both Wasm backends, with SIMD use enabled only for modules that actually emit explicit vector operations. | Set a global Clang Wasm SIMD default after a measured decision as described in the earlier ideas review. |
| Feature metadata | Keep `module.json` as the export map and write `module.features.json` containing `{"required": ["simd128"]}` for a SIMD-requiring Wasm binary. Both build paths remove stale feature metadata when building a scalar module into the same output. Host tooling can read it before loading. | Version the `module.json` schema and update every consumer to a new envelope containing exports and required features. |
| Whole-value equality and traits | Approve `==`/`!=` with the scalar rules in section 2. Decide whether this supplies `Equal` automatically for generic constraints and derived equality in the initial slice. Recommend supplying it through the existing `Equal` implementation machinery. | Defer trait conformance separately while supporting only direct vector equality. |
| Opcode prices | Review the pricing policy in section 3 and approve explicit per-opcode prices for all emitted standard SIMD128 instructions, including automatic vectorization and expensive operations. Keep normal Clang optimization and validate the inventory against actual compiler outputs before emission. | Leave emission disabled pending an agreed cost model. Existing unpriced-opcode rejection remains in force. |

Once these choices are approved, implement the shared type contract first,
then the interpreter and C operations, and the Direct fallback against that
contract. The profiler decoding prerequisite landed in #235. The pricing
prerequisite is open. Keep one code PR in review at a time and publish the
first vector surface only after all four backend fixtures and the approved SIMD count gate are ready.
