# Foundation roadmap

Each stage must preserve interpreter/native/Wasm agreement, diagnostic rejection
cases, checked runtime failures, and ownership/lifetime sanitizer coverage.

1. **Implemented: bounded integer comptime.** `comptime N: usize`, affine array
   lengths, explicit `where` requirements, conservative proofs, concrete rechecking,
   specialization reuse and hard limits. See SPEC.md for the supported subset.
2. **Implemented: enums and exhaustive statement matching.** Tagged unit/payload
   variants, structural equality, consuming matches for owners, and immutable arm
   bindings. Matches lower through the existing ownership/origin/cleanup passes.
   Borrowed matches, generic enum declarations, guards, and match expressions remain
   outside this subset; see SPEC.md.
3. **Next: explicit backend layouts and operations.** Separate target layout, checks,
   evaluation sequencing, and cleanup operations from C emission. Current IR is
   nested structured nodes; JSON export is not a flat indexed IR or stable ABI.
4. **Incremental direct Wasm.** Start with scalar functions and structured control,
   then add aggregates, checked operations, errors, capabilities, allocation and I/O.
   Unsupported features must fail explicitly. Keep C/Clang as the reference backend.
   Full-subset compatibility is a gate before making this the default Wasm backend.

Measure frontend, emission, target compilation/linking, and guest startup separately.
The original benchmark used combined native library + executable + Wasm timing.
Use `benchmark.py LABEL --target wasm` for Wasm-only builds; reports now record the
target. Neither timer isolates the proportion spent inside Clang. A sub-10-ms direct
Wasm build is an experimental target for small inputs, not an existing guarantee.

Self-hosting follows adequate collections, strings/interning, file I/O, compiler
representation, and bootstrap reproducibility. Enums alone do not provide these.
