# Crank principles

These values decide trade-offs in Crank. The owner approved them. When a
proposal conflicts with one, the proposal changes or the conflict is recorded
as a decision. Each value lists decisions it has already settled and the test
new work must pass.

## 1. Safety by default

**Safe code has no undefined behaviour.**

- Integer arithmetic, indexing and numeric conversions are checked and trap
  instead of wrapping or reading out of bounds; other numeric conversion is
  explicit ([SPEC: Static rules](../SPEC.md#static-rules)).
- Ownership and inferred borrowing are checked statically
  ([SPEC: Ownership](../SPEC.md#ownership)). A mutable argument needs `mut` at
  the call site, and overlapping argument roots are rejected when one has
  exclusive access ([SPEC: Static rules](../SPEC.md#static-rules)).
- Foreign calls need a lexical `unsafe { ... }` scope in their own function, and
  foreign objects are content-pinned and hashed before linking
  ([SPEC: Native scalar C imports](../SPEC.md#native-scalar-c-imports)).

**The test for new work:** Can any safe program reach undefined behaviour
through this change? If the rule is conservative, is the conservatism stated?

## 2. Checks we can prove away cost nothing

**A check is removed only with a proof, and the proof is written down.**

- Additions bounded by call count are emitted unchecked only for one exact
  return shape, with the induction argument in
  [SPEC: Additions bounded by call count](../SPEC.md#additions-bounded-by-call-count)
  (#73).
- Fixed-array index proofs (#73) and range-proven Direct Wasm checks (#74)
  remove checks the compiler can prove redundant; everything else stays
  checked.
- Symbolic comptime requirements reject unknown proofs; there is no general
  solver or path-sensitive guess ([SPEC: Static rules](../SPEC.md#static-rules)).

**The test for new work:** Is there a proof that the removed check can never
fire, and is its soundness argument in SPEC.md?

## 3. One meaning, every backend

**The interpreter, native C, Clang Wasm and Direct Wasm agree on every result
and every trap.**

- Differential validation compares exact integer results, float bits and trap
  outcomes across backends
  ([ROADMAP: Differential validation gate](../ROADMAP.md#differential-validation-gate),
  [SPEC: Experimental direct-Wasm stages](../SPEC.md#experimental-direct-wasm-stages-15)).
  Seeded scalar programs extend the fixtures; a larger fuzz corpus is future work.
- A rule change lands on all four backends at once: call-count sums share one
  analysis and are a 64-bit wrapping add everywhere (#73).
- Float division is moving from a trap on zero to IEEE 754 results; this is in
  progress and must land on every backend together.

**The test for new work:** Does the change behave identically on all four
backends, and does a differential test show it?

## 4. Performance at or beyond C, Rust, Go and Zig, measured honestly

**Crank aims to match or beat these languages, and reports where it does not.**

- Deterministic executed-instruction counts are the primary evidence; timing
  is secondary. `bench_changed.py --max-count-increase 1` gates a change at
  +1% of executed cost, where bulk copies and fills are weighted at one
  instruction per 8 bytes (`bench_changed.py`, `BYTES_PER_INSTRUCTION`).
- Competitors are compared at release settings. Target: C at `-O3`, Rust at
  `opt-level=3`. The harnesses today build C at `-O2`, Rust at `opt-level=2`
  with overflow checks, Go with `go build` and Zig at `ReleaseSafe`
  (`benchmark_programs.py`); moving C and Rust to the target is open work.
- Gaps are reported with their measured cause, such as the Direct Wasm
  expressions gap from calls V8 never inlines ([ROADMAP](../ROADMAP.md)).

**The test for new work:** What do the deterministic counts say, against which
baseline? If Crank is slower, is the cause named?

## 5. Explicit over implicit

**What a program costs and owns is visible in its source.**

- Ownership transfer uses `move`; owners are destroyed deterministically after
  their last use, with `defer` for scope-exit work and no garbage collector
  ([SPEC: Evaluation and cleanup](../SPEC.md#evaluation-and-cleanup)).
- Allocation happens only through explicitly allocating operations and
  checked allocation domains
  ([SPEC: Errors, capabilities, and allocation](../SPEC.md#errors-capabilities-and-allocation),
  [SPEC: Allocation domains](../SPEC.md#allocation-domains)).
- Capabilities are declared with `using C` and bound with `with C = value`;
  I/O requires `IO`. Errors are `!T` values; ignoring one is rejected.
- Function effects are summarised from IR ([function effects](function-effects.md)).

**The test for new work:** Can a reader see from the source where this
allocates, transfers ownership, fails or touches a capability?

## 6. Zero cost when unused

**A feature costs nothing in programs that do not use it.**

- `comptime` parameters specialise into concrete functions and are erased from
  the call ABI ([SPEC: Static rules](../SPEC.md#static-rules)).
- Generic data elaborates to distinct concrete types
  ([SPEC: Concrete generic data](../SPEC.md#concrete-generic-data)).
- Every new feature ships with a benchmark under the count gate.

**The test for new work:** Does a program that does not use this feature
execute the same instructions as before? Which benchmark covers the feature?

## 7. Follow established standards

**Where a standard exists, Crank follows it rather than inventing semantics.**

- Floats follow IEEE 754; differential checks compare float bits and preserve
  signed zero.
- Native interop uses the C ABI; `module.h` carries the generated C
  declarations ([SPEC: Modules and target contract](../SPEC.md#modules-and-target-contract),
  [C interop](C-INTEROP.md)).
- Wasm output follows the WebAssembly specification and runs under Node and
  standalone Wasmtime in CI ([CI](CI.md)).

**The test for new work:** Which standard covers this behaviour, and does the
change follow it? If not, is the departure recorded and justified?

## 8. Measure, then decide; record decisions

**Evidence comes before a choice, and the choice is written down.**

- Language rules and their soundness arguments live in [SPEC.md](../SPEC.md);
  design notes live in [docs](.); status and next actions live in
  [ROADMAP.md](../ROADMAP.md).
- Negative results are recorded: inlining the checked helpers (#59) and
  branches kept off `dev` are listed with the reason in ROADMAP.md.

**The test for new work:** What measurement supports this decision, and where
is it recorded, including if it failed?
