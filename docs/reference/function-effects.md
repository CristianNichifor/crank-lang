# Function effect summaries

`function_effects.compute_function_effects(ir)` computes deterministic
per-function may-effect summaries from lowered IR. It is an observational
analysis only: it does not annotate IR, reject source programs, or certify
purity. The result uses version 1 fields `may_mutable_state`, `may_io`,
`may_allocate`, `may_release`, `may_allocator_mutation`, `may_foreign`,
`may_unknown`, `may_trap`, `may_diverge`, and sorted `reasons`.

Direct effects propagate across calls to a monotone fixed point, including
recursive call graphs. Unknown nodes, intrinsics, and foreign calls are
conservative; their summary carries unknown and possible side-effect flags.
Owned parameters and locals may be released during cleanup, even when source
code has no explicit `drop`. Destroying a value is a call of its `Drop` body and
of those of the values it holds, so a function that may destroy such a value has
the effects of that body; a function that only moves the value on is counted too.
Mutable formals and `mut` call arguments count as
possible state writes. `identity_token()`, `live_allocations()` and a clock
read observe runtime mutable state.

These flags do not describe exact execution paths. `may_trap` and
`may_diverge` are separate from effects on state and resources. A false value
does not prove termination, absence of resource exhaustion, safety for
autovectorization, or general purity. Consumers must not infer purity from
absence of a `mut` formal or `using` declaration.

Run `python crank effects FILE` to print a deterministic JSON report with
schema `uni.function_effects` and version `1`. The command parses, checks, and
lowers the source before analysis. It does not create an interpreter or invoke
the program, native foreign functions, or allocator callbacks. The report is
informational and does not authorize optimization or rejection decisions.
