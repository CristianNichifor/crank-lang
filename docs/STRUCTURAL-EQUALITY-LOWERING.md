# Direct Wasm scalar leaves in structural equality

Structural equality still evaluates both source expressions once, snapshots
values under the existing rules, checks sequence lengths before element loads,
and short-circuits on a mismatch. Records compare fields rather than padding;
enums compare active variants. Aggregate recursion and error-result semantics
are unchanged.

Scalar leaves now emit typed loads followed directly by the corresponding Wasm
`i32.eq`, `i64.eq`, `f32.eq` or `f64.eq`. Previously they called a numeric helper
whose entire body was `local.get 0; local.get 1; <type>.eq`. This removes one
helper invocation per visited scalar leaf. It does not remove bounds checks,
change byte-comparison algorithms, add SIMD, change ABI or alter allocation.
Floating-point equality still makes signed zero equal and NaN unequal.

The regression suite checks exact equivalence with the numeric helper's code
and signature, absence of leaf-comparison helper requests, numeric extremes,
NaN/infinities/signed zeros, and the existing length/evaluation-order/overlap/
record-field fixture against Clang Wasm.

This is a code-generation simplification, not a measured runtime speedup. JITs
may already inline the former helper. A paired clean-snapshot borrowing and
resident-parser measurement is required before claiming lower execution time.
The earlier descriptor-hoisting experiment in PR #5 remains a separate change;
this implementation does not include it.
