# Proposed language and verification rules

Status: partly built.

- Built: [scoped teams](../reference/work.md#reusing-a-scoped-team), effect checks at the worker
  border, [checked item documentation](../reference/checked-docs.md), IR verification and code
  generation budgets. Each section says what is current.
- Not built: `requires` and `ensures`, deferred by the [spelling decision](#spelling-decision).

[SPEC.md](../../SPEC.md) remains authoritative. Except where marked current, the spelling and
behavior below are proposals. Do not teach them as accepted syntax or assign diagnostic numbers
until the corresponding compiler, tooling and negative tests land together. The [delivery
plan](full-language.md) defines the order of implementation.

## Fit with the language principles

Review decisions against the [eight owner-approved principles](https://github.com/CristianNichifor/crank-lang/blob/344aa097bcbb68c98ec797359dd0f2f747e9d091/docs/PRINCIPLES.md).
Use the current SPEC for syntax. The older principles document contains
historical spellings. Follow [syntax ergonomics](syntax-ergonomics.md) and
the [quick reference](../reference/agent-quick-reference.md) for examples.

| Principle | Consequence for this proposal |
| --- | --- |
| 1. Safety by default | A false enforced contract traps even in release mode. Keep ordinary external input failures as typed errors. No unchecked assumptions from prose or foreign code. |
| 2. Prove away checks | Put each soundness argument in SPEC before enabling removal. Test the near miss where the guard protects a different slice or an earlier value. |
| 3. One meaning on four backends | Compare results, traps and cleanup on all engines. Test physical concurrency separately. A sequential executor cannot be used as evidence of worker progress. |
| 4. Honest performance | Count the entry guard, call and loop together. Moving one check to another site alone is no speedup. Report C, Rust, Go and Zig comparisons with release flags and identical inputs. |
| 5. Explicit costs and authority | Preserve `move`, `ref`, `mut`, `try`, capability parameters and caller storage. No implicit task heap, extra worker pool or invisible grant. |
| 6. Zero cost when unused | Compare ordinary programs before and after each feature. Require unchanged executed work and imports. Measure compiler overhead separately. |
| 7. Standards | Preserve C ABI layouts, IEEE floating-point behavior and Wasm validation. Keep backend-specific target choices out of portable source. |
| 8. Evidence before decisions | Prototype against real callers. A new source form needs a failing example that existing constructs cannot express as clearly, a measurable benefit and a recorded rejection case. |

**Syntax rule.** Try an ordinary qualified library call first. Keep
ownership modes visible at the call site. Add compiler syntax only when a
library cannot express the checking or lifetime rule. No new method syntax,
attributes, proof operators, lifetime names, detached threads or coroutine
keywords. Compare the number of declarations, tokens and diagnostics on
existing examples before stabilizing any new form.

## Scoped teams

**Current implementation.** [Scoped teams](../reference/work.md#reusing-a-scoped-team)
reuse an executor and a checked submission lifetime. The caller constructs
a batch before moving the team, binds the pending value inside the scope,
spawns named workers, joins them and recovers the team. The
[two-submission fixture](../../tests/fixtures/work-team.crk) also exercises
caller-owned ordered output. A worker borrows the batch and its own output
slice. The task scope supplies execution authority.

**Ordering by input.** Callers can prepare a batch and reset one slot per
input with `work.result_batch`. Each `work.Result(E, T)` distinguishes
unstarted work, a completed value and a typed failure. After joining the
workers, `work.first_failure` selects the lowest failed input index and
returns its typed error. Unhandled task failures still follow the scope's
spawn order.

**Target behavior for the full batch API**

- Create a team from the enclosing executor and caller-owned storage. The
  budget comes from the executor and host configuration, including the
  caller. Do not introduce a second thread-count argument. No new
  host token, ambient allocator or detached thread is created.
- Submit a bounded batch of disjoint inputs and result slots. The scope owns
  one affine pending handle at a time per team. A submission failure leaves
  all slots untouched. A successful submission holds every loan until join.
- Join consumes the handle and publishes results in input order. For typed
  failures, drain admitted work before returning the first failing input in
  source order. Cancellation stops new claims. Completed work remains
  observable, and unstarted slots are marked separately. No writes may occur
  after join. A new submission uses a fresh generation.
- Scope exit joins outstanding work under the enclosing policy before releasing
  storage. Reject escaping handles, reuse of consumed handles, overlapping
  outputs and passing a team to its own workers. Preserve existing trap rules.
- A sequential executor performs the same logical work without spawning
  workers. Parallelism changes scheduling, never the required authority.
  A command explicitly requesting workers must diagnose an unsupported
  program or host instead of reporting unobserved concurrency.

The host supplies the readiness loop, and the caller lends storage for
in-flight operations. Ordinary blocking calls do not silently acquire a
suspending ABI.

### Waiting and host resources

Keep the existing single-connection entry point intact. For multiple live
connections the host supplies an explicit bounded table of grants. Claiming
a slot yields a single affine connection. Reject a duplicate claim, an
out-of-range slot or an endpoint outside the grant before opening any new
resource. Splitting a connection cannot duplicate a direction. The two
halves must come from the same live generation to reunite. Ordered WASI
batches retain one live connection at a time.

A suspended operation holds its exclusive loan and stores its continuation
in caller-provided space. Reserve a slot before any observable I/O. If space
is unavailable return a typed resource error before consuming bytes. Bind
completion to the operation, handle identity and generation. A late wakeup
for a retired generation has no authority over a reused slot.

Recheck cancellation and the original monotonic deadline at each retry.
Account for bytes already transferred exactly once. A completed transfer
wins over a simultaneous cancellation. If no transfer completed and both
cancellation and expiry are observed together, report cancellation. Join
drains pending OS completions before memory reuse. A synchronous regular-file
call can finish late. The API must report this limitation. Never switch to a
different file, resolve an ungranted name or open a replacement connection
on retry. Keep socket batches explicitly ordered and bounded by host grants.

## Function contracts

Proposed signature suffixes appear after the existing return, context and
constraint clauses and before the body, in this order.

```ebnf
verification = [precondition] [postcondition] ;
precondition = "requires" "{" predicate "}" ;
postcondition = "ensures" "{" predicate "}" ;
```

Use `where` for existing compile-time constraints. Its unknown obligations
are rejected at compile time. The proposed `requires` and `ensures`
describe value checks that can remain at runtime. Use normal `and` inside
a predicate. Braces delimit a single expression. The only candidate new
signature words are these two. Example for review, currently unimplemented:

```text
fn byte_at(buf: []u8, index: usize) -> u8
    requires { index < buf.len }
{
    return buf[index]
}
```

This trivial accessor is a negative design control. Ordinary indexing already
traps. Keep the shorter function unless the boundary expresses a reusable
obligation. For example, a single length relation protecting every iteration
of a two-slice loop could justify a clause. First compare the equivalent
entry guard using existing syntax and improve its analysis. For a recoverable
bad index use the existing typed error path. Do not change failure policy to
make the optimizer happy.

The [guarded copy benchmark](../../tools/bench/guarded_slice_copy.crk)
stores `source.len` in an immutable `count`. It returns `false` if
`into.len < count` and copies bytes under `i < source.len`. The two
lengths stay stable. The ordinary entry guard proves the whole loop safe
in both compiled emitters, including when written with the local length
snapshot. Native code generation retains zero element checks in the copy
function, compared with one at `6c852d9e`. A clause would add no bounds
proof here. A reusable API obligation would need a separate reason to
prefer a clause over the explicit `false` result.

The benchmark copies 8,192 bytes 200,000 times and prints `9399737 101`.
Each iteration changes the first source byte, calls the guarded loop and
samples the destination. All implementations used this same workload
and produced the same checksum. The first run of each executable was
discarded. The table shows medians and ranges from seven measured rounds
with alternating execution order on one x86-64 AMD EPYC-Rome CPU.

| Native executable | Release build | Median ms | Range ms |
| --- | --- | ---: | ---: |
| Crank at `6c852d9e` | `--target native --release --native-lto none --scalar` | 20.889 | 19.110–27.489 |
| Crank with length snapshots | Same flags | 20.896 | 19.216–42.657 |
| C, Clang 22.1.8 | `-std=c11 -O3 -fstack-protector-strong -fPIC` | 20.782 | 19.359–48.343 |
| Rust 1.99.0 | `-C opt-level=3 -C overflow-checks=yes` | 2.400 | 1.994–6.199 |
| Go 1.27.4 | `go build -trimpath` | 1,214.670 | 1,197.587–1,268.882 |
| Zig 0.17.1 | `-O ReleaseSafe -lc` | 27.022 | 25.410–29.544 |

Native timings include process startup and output. A separate Direct Wasm
run used `--target wasm --wasm-backend direct --release` and Node 24.11.1
with the [benchmark driver](../../tools/bench/benchmark_programs_wasm.mjs).
Median guest time went from 1,242.387 ms (1,202.696–1,318.461) to 1,147.317
ms (1,135.645–1,177.930). The guest interval starts after instantiation
and covers the call to `uni_run`, including entry guards and copy loops.
The two native Crank medians differed by 0.007 ms. Cross-language
numbers are whole-program observations, and release compilers may
specialize the loop.

These words are contextual here. Existing identifiers and declarations
without suffixes retain their current meaning. For the first implementation
accept matching integer types, boolean literals, immutable scalar parameters,
immutable slice lengths, comparisons and short-circuit conjunctions. Allow
`result` only for a successful scalar return in a postcondition. Diagnose an
ambiguous binding. Exclude calls, indexing, user-defined operators, mutable
observations, allocation, casts, quantifiers and arithmetic in predicates.
Use `index < buf.len` for a `usize` index. A signed lower bound needs its
own evidence. Never silently convert a signed value to an unsigned length.

1. Check operands, moves and loans normally. Evaluate arguments once using
   existing evaluation order. At callee entry, check preconditions in
   declaration order before executing the body. Public, exported and
   indirect entries require the same protection as internal calls.
2. On each successful exit, compute the return value once, perform normal
   exit cleanup, then check postconditions before making the result visible.
   Preserve immutable input facts needed at that point. A typed error bypasses
   success postconditions. A trap follows existing non-unwinding semantics.
3. A false predicate traps at its source range in every build mode. Preserve
   an unproved check. A no-trap profile rejects any remaining possible trap.
   Fuzz both satisfying inputs and violating inputs with expected traps.
4. Only a dominating enforced predicate or a proof valid on **all** incoming
   paths supplies an optimization fact. Do not remove the last enforcing
   check by assuming its own conclusion. Keep checks for untrusted foreign
   results. Invalidate affected facts after mutation, alias writes, moves
   and unknown calls. Intersect known predicates at joins and widen numeric
   ranges to cover every predecessor. Discard precision at a loop if a
   bounded analysis cannot establish an invariant.
5. The first release uses length and integer facts for bounds. Overflow
   elimination needs a separate proof for the operation and its exact width.
   Preserve widening, wrapping and trap semantics. Report the reason for
   each retained or removed check, including the origin of any contract fact.

Start with direct, concrete Crank functions. Reject clauses on foreign
declarations, trait slots and unsupported generic forms until their calling
and substitution rules are specified. If an annotated concrete implementation
is reached indirectly, preserve its checks inside the implementation.

### Ordinary-syntax runtime prototype

The [ordinary Crank fixture](../../tests/fixtures/contract-predicates.crk)
asserts an unsigned slice bound and a signed lower bound at entry. It uses
`try` to call a helper with deferred cleanup, binds its successful result
once, and then asserts the result predicate before returning. The helper
has multiple successful returns, so this layout gives them one shared
assertion and error handling stays explicit. A recoverable byte lookup in
the same fixture returns a typed error for an invalid index.

The [differential tests](../../tests/test_contract_predicates.py) compare
traces and source-positioned diagnostics in the interpreter, native C,
Clang Wasm and Direct Wasm. They cover these observations.

| Input or exit | Expected observation |
| --- | --- |
| Empty input, first invalid index, negative signed input | Argument expressions run once in order. Entry fails with R010 before the body runs. |
| Last valid index, successful early return | The body computes the result once, completes cleanup and publishes the checked value. |
| Maximum valid signed result, then signed overflow | The maximum publishes successfully. The next input traps with R002 at the addition and abandons deferred cleanup. |
| Successful early return with a false result predicate | Body cleanup runs, then the success assertion traps with R010 before publication. |
| Typed error | Body cleanup runs and the caller sees the exact error. The success assertion is bypassed. |
| Access with no enforcing guard | The first invalid index traps with R004. |

Release tests exercise false entry and success predicates on each compiled
backend. A separate generated-code comparison removes the ordinary entry
guard from the same two-slice loop and sees one retained destination check
in C and Direct Wasm. With the guard present both emitters remove it.
Run the fixture with
`./crank test tests/fixtures/contract-predicates.crk --backend all`
and the differential cases with
`python3 -m unittest discover -s tests -p test_contract_predicates.py`.

### Spelling decision

Defer `requires` and `ensures` for this release. Use entry assertions for
programming invariants, typed guards for recoverable input and an ordinary
successful-return assertion when the caller-visible result needs checking.
Keep improving proofs derived from those constructs.

The [API comparison fixture](../../tests/fixtures/contract-api-comparison.crk)
runs the existing library declarations on all four backends. The
[comparison test](../../tests/test_contract_api_comparison.py) uses the Crank
lexer to count significant tokens in the checked statement and the candidate
clause. The count excludes whitespace and assumes both spellings use the
same function declaration and body. Candidate clauses are sketches.

| Existing API and obligation | Current spelling and tokens | Candidate and tokens | Result |
| --- | --- | --- | --- |
| [`float.dot`](../../core/float.crk), equal input lengths | `assert(left.len == right.len)` (10) | `requires { left.len == right.len }` (10) | Both spellings would need one runtime check at entry. Equal empty slices succeed and a mismatch in either direction traps at the ordinary assertion. The API is generic, outside the first concrete-only proposal. |
| [`views.chunks`](../../core/views.crk), positive chunk size | `assert(size > 0)` (6) | `requires { size > 0 }` (6) | Empty input with positive size and a short final chunk work. Zero size traps even on empty input. The API is generic. |
| [Endpoint output](../../core/net_address.crk), sufficient destination capacity | `if data.len > out.len { fail Error.NoRoom }` (14) | `requires { data.len <= out.len }` (10) | The shorter clause changes a typed refusal into a trap. The real guard leaves the destination untouched on failure and proves both accesses in the copy loop. C and Direct Wasm emit zero element checks in that function. |
| Same endpoint copy, successful byte count | The existing body returns `data.len`. An explicit `assert(result == data.len)` would cost 8 predicate tokens plus the binding. | `ensures { result == data.len }` (8) | The equality is visible in the return expression. Neither assertion nor clause removes a check or helps handle the error. |

The two entry assertions use the same number of declarations, source
tokens and checks as the candidate. A signature location could make the
predicate easier to find, but the exercised examples do not require new
syntax for enforcement, diagnostics or code generation. The ordinary
runtime prototype handles a shared check for multiple success exits and
preserves the typed-error and cleanup order. The real endpoint guard and
the unproved copy control show that the useful distinction is whether an
enforced fact dominates the access. The guarded-copy timings above
measure the ordinary form, including its guard. There are no candidate
runtime measurements.

Reopen the decision with a real concrete API whose reusable caller
obligation is materially clearer or enables a measurable improvement
unavailable with ordinary guards. Compare equivalent failure behavior
and total execution cost, retain the unproved control, and cover
diagnostics and cleanup across all four backends before adopting syntax.

### Effect limits

**Current implementation.** [Module API output](../guides/module-api.md)
accepts `--effects` for inferred summaries. Both Wasm worker compilers
check compute tasks and report the origin of rejected effects.
The [effect reports](../reference/function-effects.md) are conservative
observations. Keep source signatures unchanged in the first version.
Expose inferred summaries beside the signature in editor and API output.
At a restricted boundary such as a worker entry or a no-trap build, check
the allowed effects from that boundary's policy. Do not require a function
to repeat every capability in an `effects(...)` declaration. Revisit
source limits only with a demonstrated caller that needs a reusable stronger
promise. An empty allowed set requires proof of absence of all tracked effects. Names correspond to the existing state, I/O, allocation,
release, allocator mutation, foreign, trap and divergence categories. An
unknown effect fails a restricted boundary. These checks do not prove
termination or rule out resource exhaustion.

Compute the transitive union across reachable calls, recursive components,
implicit cleanup and contract checks. For an indirect call include every
possible target or report unknown. Check generic instances after specialization. Check every possible trait
implementation against the same boundary.
A limit cannot create a capability, waive a loan check or authorize a worker
operation. A possible contract failure counts as a trap. Report the originating
operation and a call chain in JSON and text. Preserve source permissions and
the existing `--no-trap` checks independently.

## Verified documentation

**Current behavior.** [documentation tests](../../crank_lang/tooling/doc_tests.py)
already run `crk test` examples in Markdown and `///` comments, including
`crk test no-run` and expected output. Keep ordinary fragments and legacy
examples unchanged. A plain fence never gains executable meaning by accident.
Run `crank test FILE.crk --docs --check-items` to validate item blocks and
run that file's examples. With `--json`, the result includes attached items,
links, rendered constants and diagnostics. Item and mention locations use
one-based lines and columns and zero-based UTF-8 byte offsets.

**Design.** Keep `///` for items and Markdown for module guides.
Strict checking remains opt-in through the documentation tool. A checked item block
must immediately precede one top-level declaration, including modifiers.
Diagnose checked blocks on locals, dangling blocks or a blank line before
the item. Preserve ordinary `//` handling. Defer a separate module
comment marker until the existing module guides prove insufficient.

| Form outside code spans and fences | Resolution |
| --- | --- |
| `[Ticket]` or `[Price.cents]` | Resolve a visible declaration or member in the item's module. A missing, ambiguous or inaccessible name fails at the link. Respect Markdown links and escapes. |
| `{MAX_BATCH}` | Resolve a named compile-time scalar or string constant. Use deterministic rendering without executing guest code. Reject runtime values and expressions outside this subset. |
| `\[` and `\{` | Render a literal opening delimiter. |

Render any contracts directly from the declaration. No `@requires`,
`@ensures` or `@verified` directives. Comments cannot alter program
semantics, constrain callers or supply elision evidence.

Capture contiguous comment text and source spans before discarding trivia.
Keep a side table keyed by declaration identity. Check links after import
and member resolution. Preserve the file, one-based line and column and
zero-based UTF-8 byte offset through extraction. Test non-ASCII text, CRLF,
escaped delimiters, refactoring, formatting, duplicate names and stale
incremental caches. Reserve new diagnostic IDs in the registry. E310–E312
already classify typed-error diagnostics.

**Current tooling.** [The CLI and editor guide](../reference/checked-docs.md)
covers opt-in validation in `check`, `build` and LSP overlays. The
`doc FILE.crk --json` view reports resolved mentions, spans and test IDs
without executing examples. The verification runner deduplicates selected
examples by declaration and ordinal, keeps compile-only examples out of
execution, and enforces the project’s permissions. The
[artifact comparison](../../tests/test_prose_artifacts.py) checks prose-only
edits against normalized ELF and Wasm content, with an executable change
as the control. This comparison excludes source metadata and does not
cover PE or Mach-O normalization.

## IR semantics and verification

**Current implementation.** [Compiler verification](../guides/compiler-guide.md)
with `crank build --verify-ir` checks call targets, task joins, cleanup
insertion, slab proofs and selected backend rewrites. During `crank verify`,
the corpus jobs check lowering and each compiled target, including debug
and release C generation. Planning the inventory alone does not run these
extra checks. [Value contracts](../../tests/test_value_contract_verify.py)
cover binding, assignment, control operands, constructors, projections,
typed failure handling and returns on fresh and reused IR. C and Direct Wasm compare structured exit
actions with the live scope state, including early returns and typed
failure propagation. Both emitters audit tracked bounds facts at writes
and guard fall-throughs and recheck slice indices against live facts before
omitting checks. Concrete ownership replay follows explicit moves and
drops across structured control flow. [Cleanup joins](../../tests/test_cleanup_join_verify.py)
track transfers through short-circuit operands and early branch exits. Last-use cleanup checks recomputed
liveness and the retained view and arena roots before it can destroy an
owner. A separate replay derives directly expressed local backing and task
loans from bound IR, checks their origin annotations, and keeps those loans
live until the concrete join. It checks cleanup on fresh and reused IR.
[Returned slice replay](../../tests/test_origin_verify.py) follows immutable
slice parameters through direct calls, including recursive calls. It
also follows borrowed record and enum results, typed successes and
mutable slice reassignment through branches and loop exits. The
[transfer checks](../../tests/test_implicit_ownership_verify.py) distinguish
consuming positions in by-value calls, selected intrinsics, constructors
and returns from shared arguments. The [backend audits](../../tests/test_backend_bounds_audit.py)
also check selected range and masked-index rewrites.

[Indirect calls](../../tests/test_indirect_verify.py) must agree with the
concrete function type, argument ownership and generated receiver adapter.
Direct receiver bindings retain their loan origins. For [module imports](../../tests/test_imported_origin_verify.py),
the verifier checks that the exported summary names legal lenders and follows
these through callers. The exporter checks the body. Consumers rely on the
interface when that body is absent.

For a [callee-derived index](../../tests/test_native_call_bounds_audit.py),
both emitters check return paths against stable slice arguments. The
[Direct Wasm guard audit](../../tests/test_direct_guard_audit.py) also tracks
which branch, earlier checked access or length binding supports a fact.
[Guarded borrowing](../reference/stored-views.md) can combine direct
immutable copies and ordered comparisons.

| Additional replay under `--verify-ir` | Evidence used | Boundary |
| --- | --- | --- |
| [Borrowed receivers](../../tests/test_redirected_receiver.py) | For directly bound reference results, follow copied views, whole-record replacements and indexed receivers. Require each backing binding that can reach the call through a branch or loop. | [Named exclusive aliases and aggregate helper results](../../tests/test_receiver_projection_verify.py) are tracked by field. [Indexed writes and mutable iteration](../../tests/test_indexed_receiver_verify.py) update possible origins. Opaque bodies can still obscure the exact field. |
| [Reborrows](../../tests/test_origin_verify.py) | Replay mutable slice parameter assignments, join branches and loop back edges, and preserve earlier views across redirects. Check cleanup against live lenders. | Only independently recovered origins are checked. |
| [Descriptor aliases](../../tests/test_descriptor_verify.py) | Express nested slices, offset-changing redirects, stored slice initializers and [branching helpers](../../tests/test_branching_slice_verify.py) as ranges relative to their original storage. Compare simultaneous loans in direct calls and record construction. | Nested direct calls share a 1,024-step search with up to 32 call levels. [Recursive and imported results](../../tests/test_recursive_descriptor_verify.py) preserve [stable projections](../../tests/test_projection_summary.py) across imports and direct recursion. Mutable paths, changing offsets and mutual recursion can require enclosing ranges. [Loop-carried reborrows](../../tests/test_loop_descriptor_verify.py) use enclosing ranges when offsets change. |
| [Indexed loans](../../tests/test_indexed_place_verify.py) | Separate distinct fields before an index. Assume indices may coincide and recheck subslice endpoints using immutable bindings and branch guards. | Only fixed array lengths can be shared across different indexed elements. Distinct indices alone never establish disjointness. |
| [Integer arithmetic](../../tests/test_arithmetic_audit.py) | Check no-trap operator, shift and divisor decisions in C and Direct Wasm. Both emitters use immutable bindings and guards. [C reduction checks](../../tests/test_native_sum_audit.py) also replay entry bounds and widened counters. A sum that C tests through its comparison must have the claimed operands and relation. | This checks selected integer omissions, not arbitrary numerical transformations. |
| [Loop induction](../../tests/test_loop_verify.py) | Check a lowered range's initializer, strict limit, index identity, writes and final unit step. At emission, recheck unchecked increments against live bounds. | [Control replay](../../tests/test_control_replay.py) checks live endpoint stability, continue routing and the order of match arm statements. [Catch replay](../../tests/test_catch_order_verify.py) checks handler order in matches and loops. |

[Direct Wasm index replay](../../tests/test_wasm_index_emission.py) checks
the emitted guard, trap location, descriptor loads and address calculation
against the selected operands. This check covers the access itself. It
assumes its child expressions supply the validated operands.

The following tests exercise failures at specific compiler boundaries.

- [Scope](../../tests/test_binding_scope_verify.py) and [call checks](../../tests/test_concrete_call_verify.py)
  reject a binding used before initialization, an inaccessible declaration,
  or a call whose argument modes or typed errors disagree with the target.
- [Consumption](../../tests/test_must_consume_verify.py) checks normal and
  typed failure exits against retained marker classifications.
  [Allocator replay](../../tests/test_allocator_pass_verify.py) checks the
  provider, operation and operand order across lowering.
- [Evaluation order](../../tests/test_sequence_verify.py) checks operand
  order, staged ownership transfers and conditional execution. It covers
  C short-circuit and catch plans, Direct Wasm boolean gates and
  [Wasm catch branches](../../tests/test_wasm_catch_verify.py), including
  held results and cleanup on the fallback path.
- [Task replay](../../tests/test_task_verify.py) checks worker signatures
  and spawn and join identities after pruning.
  [Wasm output checks](../../tests/test_wasm_output_verify.py) validate
  frame reservations, carrier signatures, serialized locals, instruction
  bodies and source offsets. External toolchains and host execution remain
  trusted.

Two additional checks cover sums and differences. The
[call-count audit](../../tests/test_call_count_audit.py) flattens each
return expression, allowing completed recursive calls and at most one
additional unit per invocation. It excludes additions inside call arguments.
The [offset audit](../../tests/test_monotone_offsets.py) checks that the
unsigned counter and immutable snapshot share a starting value and that
the counter can only increase through checked additions.

For [bounded accumulators](../../tests/test_accumulator_audit.py), the
verifier recovers the counter's starting value and exit test, checks
intervening writes and replays operand ranges at each permitted update.
It accepts only the supported guarded loops within its 256-step budget.

The [artifact regression](../../tests/test_ir_verify.py) compares both fresh
and previously lowered programs with ordinary generation. In each case
the verifier must preserve valid output and report corrupt evidence before
publication.

[Lowering](../../crank_lang/ir/ir.py) invokes the
[structural verifier](../../crank_lang/ir/ir_verify.py). Mandatory checks
stay enabled. `--verify-ir` adds read-only checks at applicable boundaries.
Crank's concrete IR uses typed nodes. Do not impose SSA dominance
or phi-node rules on representations that do not contain them.

| Boundary | Invariant to check | Deliberate negative fixture |
| --- | --- | --- |
| Resolved source to concrete instances | Each use has one binding, the expected type and an origin. Calls agree with instantiated parameter modes and error types. | Change a callee argument type or leave an unresolved instance. |
| Ownership and cleanup lowering | Preserve move state, outstanding loans, ordered exit actions and task joins in explicit validation metadata before erasing source facts. | Delete a join or duplicate a cleanup on one typed-error edge. |
| Control-flow or proof rewrite | Preserve side-effect order, short-circuiting, trap locations and reachable exits. A removed check must cite a dominating guard, stable operands and a valid range. | Mutate a bound between guard and use or remove one predecessor guard. |
| Pruning, inlining and backend preparation | All retained calls, task tables and debug references point to live definitions. Carrier layout, alignment, stack ownership and source ranges match the selected target. | Retain a dead task ID or select an out-of-range Wasm local. |

Report the first failing pass, function, target, invariant and original
span via the internal diagnostic path. Stop before publishing code or a
cache entry. Check fresh and reused IR. Verification must leave successful
code generation unchanged. If a stage lacks required validation metadata,
report the missing evidence. A valid final tree alone cannot establish
that earlier ownership decisions were preserved.

## Code generation budgets

The [compiler test suite](../../tests/test_codegen_budgets.py) checks every
`.crk` file directly inside [codegen-budgets](../../tests/fixtures/codegen-budgets/).
Adding a fixture there enrolls it in CI. Each fixture needs at least one
assertion. Run `python3 -m tools.checks.codegen_budgets tests/fixtures/codegen-budgets/*.crk`
to see the measurements locally, or pass one fixture path for a focused run.

Use one directive per backend, source function and
metric. For example, `// codegen: native function=lookup bounds==0` checks
an exact count, and `// codegen: direct-wasm function=lookup locals<=4`
checks an upper limit. The harness resolves exactly one concrete
specialization declared in the fixture, accepts either LF or CRLF line
endings and records the backend, hosted profile and target with each result.
Malformed directives and missing functions, metrics or backends are errors.

The native budget counts retained element and range checks in C lowering,
including inline bounds traps. Direct Wasm counts declared locals excluding
parameters. A directive such as `// codegen: direct-wasm function=clamped body_bytes<=95`
limits the encoded function body, including local declarations and the final
`end` opcode, excluding the size prefix. These metrics require no LLVM text,
assembly or native toolchain. The test suite checks passing
and deliberately failing budgets.

Use `// codegen: native function=main allocs==3` only in a trusted
[workload](../../tests/fixtures/codegen-budgets/allocations.crk). This directive
builds and runs the fixture once with Clang and the native allocation profiler,
empty stdin and a 30-second execution timeout. A nonzero exit or missing
profile fails the check. The count covers successful Crank system and arena
allocations throughout the run, including callees. Use `system_allocs` for
the heap (including arena backing) and `arena_allocs` for arena blocks.
Growth counts as an allocation plus a release. Foreign library allocations
are outside this metric. Keep wall time outside source assertions.
Existing workload count gates still apply independently.
