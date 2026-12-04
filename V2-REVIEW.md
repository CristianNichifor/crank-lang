# v2 proposal: relationship to the compiling core

Reviewed from `/home/cristianvn/Downloads/Work/suggestions-new-lang.md`.
The document is a design input, not a declaration that these features exist.

## Integrated into the current milestone

- Python implementation before self-hosting.
- Mutable value semantics for plain values, explicit exclusive mutable access.
- Typed, specialized structured IR shared by interpreter and compiler.
- Generic body checking followed by concrete specialization checking; concrete
  invalid operations such as floating-point modulo are rejected.
- Synchronous scoped capabilities; compiled calls pass a hidden context pointer.
- Real native and core Wasm compilation, embedded compiled tests, a minimal library.
- Real selective imports, exported/public symbols, private module identities.
- Move-only owning buffers, explicit allocation errors, deterministic cleanup.
- Tagged enums, exhaustive statement matching, and ownership-aware payload transfer.

## Completed next milestone: inferred views and liveness

Read-only `[]T` can now be returned from read-only slice parameters and bound to
local `let` variables. Fixed-point function summaries retain every possible origin
across branches and recursive calls. Call sites substitute backing bindings; active
views prevent mutation, moves, and early destruction of those bindings. Ranges use
`data[start..end]`, with checked half-open bounds. No lifetime syntax is required.

Views of locals, temporary storage, mutable parameters, consumed owners, and value
parameters cannot be returned. Views cannot be stored in records, arrays, or error
payloads. Mutable returned views and custom allocator provenance need a separate
safety design. This remains lifetime/provenance analysis even without annotations.

Owning buffers and owning aggregates receive explicit last-use drops in typed IR.
The analysis accounts for branches, loop backedges, view origins, and deferred uses.
Drops occur at statement boundaries in the declaring block, conservatively across
control flow. Deferred calls retain exit-time semantics. Expression temporaries are
cleaned up at full statement boundaries. This does not implement arbitrary resource
destructors or guarantee the earliest possible release on every path.

Explicit `move` is retained. Automatic copy-to-move optimization must preserve
observable copy and destruction behavior and remains a later milestone.

## Implemented bounded integer compile-time values

Parsing identifies syntax; generic constraints are checked during semantic analysis.
The compiler now checks numeric type and integer value parameters, accepts affine
array lengths such as `[channels + 1]T`, canonicalizes affine shape equality, and
checks explicit `where` constraints with matching assumptions and per-symbol
intervals. Calls are concretely specialized and rechecked. Expression/constraint
sizes, integer values, and specialization count have explicit limits in SPEC.md.
It does not execute comptime loops or arbitrary functions, prove general integer
constraints, or eliminate runtime bounds checks.

## Implemented enums and exhaustive statement matching

Enums support unit variants and one typed payload per variant. Plain enums copy;
any owning payload type makes the entire enum move-only. `match move value`
consumes an owning enum and binds the active payload to an immutable arm local.
Every variant is required exactly once. `_` discards a payload while preserving
automatic cleanup. Nested matches support nested enums without nested-pattern syntax.

Checked matches lower to ordinary branches and bindings before ownership, origin,
and liveness analysis. Equality, printing, and cleanup use only the active payload.
The current C representation is a tag and union, with no external enum ABI promise.
Borrowed matching, generic enum declarations, guards, wildcard arms, recursive value
layouts, and match expressions remain unsupported. Enums alone do not provide the
collections, strings, file I/O, or bootstrap process needed for self-hosting.

## Claims to narrow in the proposal

- A hidden context pointer is a calling convention, not a proof of zero cost,
  zero runtime state, or safe async lifetimes.
- WIT emission alone does not provide Component Model execution or zero-copy calls.
  Host adapters, canonical lowering/lifting, allocation, and ownership contracts
  still need implementation and testing. The current output is core Wasm.
- C ABI interoperability still depends on layouts, target ABI, pointer validity,
  error conventions, and ownership. Only scalar C exports exist here today.
- Function signatures help parallelism but do not eliminate dependencies caused by
  compile-time execution, specialization, or module/type resolution.
- A lossless tree and structured diagnostics do not establish that an automatic
  source edit preserves intent.
- Rust-equivalent safety, Go-equivalent compile times, 32 KiB deployability, and
  universal portability need measured workloads and validation, not a feature list.
- “Zero sigils” conflicts with the examples' `[]`, `!`, `*mut`, and `->`. Describe
  the syntax as reduced-punctuation instead, and derive the keyword count from the
  actual grammar rather than keeping 26 as an architectural requirement.

## Example-specific corrections

The sample `Buffer { samples: []f32 }` is a borrowed record if `[]f32` is a view;
it is not an owning buffer merely because it is wrapped in a record. Returning an
allocated slice requires a clear owner and destruction responsibility. The sample
`louder` returns `Buffer`, not an explicit reference, so its value/view behavior
must be specified. `apply_gain` changes the supported generic model from numeric
**type** arguments to integer **value** arguments. These are separate extensions.

The implemented milestone keeps owned `Buffer(T)` distinct from borrowed `[]T` and
retains explicit moves. Bounded integer comptime and exhaustive enum matching are
implemented. Structured backend layout, check, sequencing, and cleanup plans are
now implemented as reusable per-operation recipes. Direct Wasm supports checked
scalar functions, structured control flow, non-owning aggregates, mutable access,
and borrowed views using a bounded shadow stack and private out-pointer ABI.
Non-owning error unions, nested success conversion, try/catch, and immutable strings
are implemented too. Error-main diagnostics use a minimal host import. Numeric
buffers, clones, ownership transfers and deterministic cleanup now lower directly
to Wasm. Synchronous scoped contexts and the current print/byte I/O intrinsics
also lower directly through the existing host contract. Async, resource-selecting
capabilities, WASI and Component Model adapters remain separate work. See `ROADMAP.md`.
Keep origin, destruction, and specialization tests as regression requirements.
Production compiler scaling and self-hosting remain separate engineering work.
