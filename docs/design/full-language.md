# Crank language release plan

Status: built.

- Built: the batches below, closed by the [#290 qualification](../status/qualification-290.md) on
  2026-12-23. The [evidence checker](../../scripts/check_release_evidence.py) stays in use for later
  candidates.

Release plan of 2026-12-21. The baseline is [dev after
#268](https://github.com/CristianNichifor/crank-lang/commit/46284ba7293cf548c642d592867911638134cc68).
At that point the [checklist](../status/completeness.md) recorded 24 met entries and one partial
entry, F23. It is an inventory of prerequisites. The batches below define additional product
commitments. They do not retroactively change what the first 24 criteria meant.

A full language release means a developer can build the five checklist
applications, diagnose ownership and host errors, check public assumptions,
and run supported programs on the published target matrix with predictable
results. The release ends at the evidence in batch 4. Additions after scope
approval go to a subsequent release unless they repair a failed criterion.
A host restriction must be visible before a user relies on that operation.

See the [principles review](full-language-spec.md#fit-with-the-language-principles) before adding syntax. Start from library calls and measured examples.

## Implementation and release evidence

[Concurrent I/O](https://github.com/CristianNichifor/crank-lang/pull/280)
and [borrowed dynamic dispatch](https://github.com/CristianNichifor/crank-lang/pull/281)
are in the language. [Compiler verification and host parity](https://github.com/CristianNichifor/crank-lang/pull/282)
passed all 31 PR checks and the [five Windows jobs](https://github.com/CristianNichifor/crank-lang/actions/runs/51104249215).
These results cover tree `37383a719e2d0f1f8165e86420cfc6102b3aad7d`.
The release still requires a single candidate with Linux, Windows and
macOS receipts and a review of every excluded operation.

The [borrowed method rules](../reference/borrowed-dispatch.md) now cover
typed errors on shared loans and direct shared loans from exclusive views.
The verifier follows indexed receiver writes, catch order and stable
projections through direct recursion. Hosted Wasm evaluates the operands
of an address-backed arena request and returns `OutOfMemory` without
granting access to a physical address.

| Batch | Implemented | Evidence still needed for release |
| --- | --- | --- |
| 0 | The baseline passed in [#268](https://github.com/CristianNichifor/crank-lang/pull/268). | None for that baseline. Run the release checks against the final candidate. |
| 1 | [#269](https://github.com/CristianNichifor/crank-lang/pull/269) added scoped submissions and compute effect checks. [#270](https://github.com/CristianNichifor/crank-lang/pull/270) adds ordered result slots, editor effect reports and unused-team controls. | Close F23 against the release tree, including actual worker participation, refusal paths and costs when unused. |
| 2 | [User-defined I/O tasks](threads-and-task-io.md#user-defined-io-tasks) preserve control flow across native waits and run on dedicated Node worker lanes. Native grants support suspension during single and exact transfers. Both Node runners support preconnected TCP and ordered guest requests. Held directories and ordered WASI requests are present. | Check overlap, cancellation, exhaustion and cleanup on each supported host. Record exclusions by operation. |
| 3 | Checked examples, effect origins, IR audits and per-function budgets are implemented. The [contract comparison](full-language-spec.md#spelling-decision) retains ordinary guards and typed errors. | Run the positive and corruption fixtures in the [verification table](full-language-spec.md#ir-semantics-and-verification) and record the limits of each check. |
| 4 | The [evidence checker](../../scripts/check_release_evidence.py) validates checkout trees, PR jobs and platform steps. | Publish one tree with all required results, versions, exclusions and cost reports. |

Passing one batch's tests does not establish parity for the others.
Keep dedicated optimization and self-hosting behind their respective gates.

## What the external projects establish

| Evidence | Decision for Crank |
| --- | --- |
| [Rattle](https://github.com/anthropics/rattle#readme) describes contracts as proof obligations over MIR, provides two agent skills and calls out known holes in its [security considerations](https://github.com/anthropics/rattle#security-considerations). | Document assumptions, publish focused workflows and check a small predicate language. Differential execution and structural checks do not prove compiler correctness. |
| [Rivr](https://github.com/rxrbln/rivr#readme) describes per-function target budgets, SSA checks between passes and machine IR checks. Its approximately 300 ms optimized build example concerns `tests/tools/sh.rv`. | Check the actual Crank IR at each applicable transformation and measure emitted artifacts. Record versions and inputs. There is no 300 ms bootstrap target here. |

Rivr's documented source build requires a C++17 compiler and make.
A self-contained code generator and a reproducible bootstrap are different
claims. Neither the quoted compiler sizes nor cross-project speed comparisons
were reproduced here. They do not establish Crank baselines. This plan assumes neither a proof assistant nor
an ISA model, a new build system, native object writers or an unsafe
replacement for affine ownership. Keep portable operations in `base:`,
host access in `core:` and pinned FFI in `vendor:`. Share portable SIMD
semantics and specialize in existing backends. Introduce a public architecture
module only if clients need an operation the portable API cannot express.

## How to ship the batches

Use separate worktrees from one pinned nightly SHA. Each row below is a
parallel assignment with one owner. Agree on shared representations first.
One integrator owns changes to the common parser, diagnostic registry and
CLI in each batch. Run focused tests on each lane, then integrate in dependency
order and run the complete local suite once. Publish one coherent promotion
per green batch where practical. Do not mix the following batch into a PR
under review. Rerun a failed job alone only when the tree is unchanged and
there is evidence of infrastructure failure.

### 0. Stabilize the baseline

[PR #268](https://github.com/CristianNichifor/crank-lang/pull/268) merged as
`46284ba7` with tested tree `b5b7a7f6d2876b4693ed9cb292575d50f96dce04`.
All 31 PR checks, the [Windows matrix](https://github.com/CristianNichifor/crank-lang/actions/runs/50829208852)
and the [macOS matrix](https://github.com/CristianNichifor/crank-lang/actions/runs/50829214539)
passed. The SIMD test accepts LF and CRLF in Clang's LLVM text while
retaining per-function checks for both floating-point reductions.

### 1. Language and execution

| Owner | Implementation | Required demonstration |
| --- | --- | --- |
| Task checker | Add the [scoped team operation](full-language-spec.md#scoped-teams) above the existing executor, using `core:work` to claim batches. Keep host authority explicit. | A Crank program submits two runtime-sized batches in one scope. Reject a handle escape, overlapping mutable outputs and use after join. |
| Native runtime | Reuse the existing pool and thread budget. Preserve progress on failed worker startup. | Observe worker participation on Linux, macOS and Windows. Cancel during batch one, drain, then reuse the team. No stale writes or leaked workers. |
| Wasm and interpreter | Record the supported Node execution model in the [thread design](threads-and-task-io.md). Map team operations to both worker runners and define sequential execution elsewhere. | Check ordered results on four engines, actual worker IDs on both Node runners, explicit refusal on unsupported hosts and clean shutdown after a trap. |
| Effects | Enforce worker and no-trap policies at restricted boundaries using the existing [summaries](../reference/function-effects.md). Expose allowed and inferred effects beside signatures in tools. Keep existing source signatures. | Reject indirect I/O, implicit cleanup allocation and unknown calls under restrictive limits. Prove a safe generic instantiation is accepted. |

**Exit.** Resolve F23 with a documented language-facing operation beyond
selecting the parallel executor. The proposed team is an extension to existing
scopes, not an additional thread authority. Do not count the C host API alone
as completion. An alternative interpretation of F23 must be recorded explicitly
before changing this criterion. Ship a team workload and demonstrate no pool
startup, heap cost or host import for programs that do not use it.

The [unused-team regression](../../tests/test_work_batch.py) compares a
small program with the same entry point after importing `core:work` or
adding an unreachable team workload. Its native build enables two threads
and instruments pool startup and allocation calls in emitted C. Both Wasm
emitters must preserve the baseline core sections, with zero imports and
no memory growth.

### 2. Host libraries

| Owner | Implementation | Required demonstration |
| --- | --- | --- |
| Native scheduling | Add a bounded set of independently granted connections per guest. Extend the existing readiness and IOCP adapters to suspend eligible waits. Store continuations in bounded caller-provided storage. | With two execution slots, stall two reads on independent grants. A third ready job must finish before either peer writes. Repeat with cancellation and a full output buffer. |
| Wasm workers | Support a preconnected TCP grant in each Node worker backend with explicit transfer ownership, wakeup and close rules. | A blocked receive and an independent file task overlap. Reject duplicate claims. Cancel after a prefix, report its exact length and resume on the same connection. |
| Windows files | Provide held-directory grants to both hosted Wasm runners using the native directory contract. Validate writes, sync, listing and relative traversal. | Exercise aliases, junction refusal, denied writes, cleanup and cursor preservation on a Windows runner. Preserve typed refusal for unsupported directory sync. |
| WASI and libraries | Add ordered TCP request batches to the Preview 1 adapter using the existing host grant model. Exercise the supported WASI 0.2 stream worlds, process limits and filesystem metadata. | Test two ordered connections, denial of a third, expiry before setup and cleanup after partial output. Never grant a new path or endpoint implicitly. |

**Exit.** Run each overlap test with an explicit rendezvous, a watchdog and
a sequential oracle. Verify resource exhaustion and deterministic error order.
A synchronous disk call may finish after a deadline. Report its actual byte
count and never promise hard preemption. This release does not require
arbitrary blocking foreign code to yield or a general WASI implementation.

### 3. Compiler and developer tools

| Owner | Implementation order | Required demonstration |
| --- | --- | --- |
| IR | Instrument existing lowering, specialization and backend rewrites with stage-appropriate invariants before allowing new check elimination. | Inject one broken fixture per invariant. Identify the first failing stage. Compare successful artifacts with verification on and off. |
| Contracts | Compare ordinary entry guards with candidate clauses on real loops. Keep one spelling for each obligation. Use the [ordinary runtime predicate prototype](full-language-spec.md#ordinary-syntax-runtime-prototype) before choosing a spelling. Add immutable value and interval facts only after differential tests pass. | On all engines test empty, last valid, first invalid, signed, overflow, early-return and typed-error cases. Show a redundant check disappears while the unproved control keeps its check. |
| Documentation | Attach opt-in checked blocks, then resolve links and constants, then reuse the existing example runner and add JSON reporting. | Rename a symbol, invalidate a constant and detach a block. Check original spans, formatter round trips, ordinary comments and existing examples. |
| Code generation | Parse fixture budgets in the test harness and count checks in the specified function and artifact. | Deliberately exceed each budget. Fail on missing metrics, ambiguous functions and unsupported requested targets. Show an unchanged release artifact for prose-only edits after excluding source metadata. |
| Developer experience | Maintain [ownership](../../skills/ownership/SKILL.md), [bounds](../../skills/bounds/SKILL.md) and [grants](../../skills/grants/SKILL.md) recipes. Wire new diagnostics into CLI and editor results. | Run every recipe against a known fixture. Assert stable JSON codes, suggestions and ranges. No network service is required. |

**Exit.** Follow the [draft semantics](full-language-spec.md). Test the same
program with and without each opt-in feature. Recheck cache invalidation,
mixed-module imports and existing syntax. Do not accept changes that rely on
stripping safety checks in release builds. No self-hosted lexer work begins here.

### 4. Release evidence

Freeze a single candidate tree. Use the existing correctness workflow for
Linux x64 and ARM64, the focused Windows PR checks, and one full Windows and
one full macOS run on the identical tree. Run the existing Windows ARM64
probe within its documented scope. A cross-build alone cannot replace a live
host test. Avoid cancelling an earlier candidate's full run by sharing its
workflow concurrency group.

| Evidence | Passing condition |
| --- | --- |
| Source and negative tests | Formatting, compiler discovery, rejection corpus, runtime traps, documentation examples and five showcase programs pass. New portable fixtures agree on interpreter, native, Clang Wasm and Direct Wasm. |
| Host coverage | Every newly promised operation has an execution test on its stated hosts. Record exclusions by operation, platform and reason. A skipped required test blocks release even when CI is green. |
| Runtime and compiler | Existing sanitizer, ownership, lockfile, fresh-build, reuse and instruction gates pass. Each new feature has a workload and an unused-feature comparison. |
| Publication | Attach tested tree ID, workflow links, tool versions, skip list and count reports. Resolve all batch exits, update SPEC, README, support matrix and checklist in the same promotion. |

A failed requirement reopens its owning batch. Do not lower a threshold,
silently remove an engine or add unrelated features to get a green release.
Retain existing behavior behind the previous opt-in path until the replacement
passes. Preserve one-command local checks in [AGENTS.md](../../AGENTS.md).

### CI tree check

Run the verifier from a clean checkout of the candidate tree with the same
Python and test dependencies as Linux CI. Keep captured evidence outside the
checkout or under ignored outputs. Capture the PR rollup and both full
platform runs as JSON.

```sh
# Start at the repository root and keep each capture separate.
root=$(pwd)
mkdir -p outputs/release
cd "$(mktemp -d outputs/release/capture.XXXXXXXX)"
mkdir reports
gh pr view "$pr" --json headRefOid,statusCheckRollup > pr.json
gh run view "$windows_run" --json databaseId,headSha,workflowName,event,status,conclusion,jobs > windows.json
gh run view "$macos_run" --json databaseId,headSha,workflowName,event,status,conclusion,jobs > macos.json
# Keep the raw log and the original ZIP bytes for every full matrix job.
# Windows ARM64 runs a single SDK test without an artifact upload.
arm_job=$(jq -r '.statusCheckRollup[] | select(.workflowName == "Windows ARM64 native teams" and
  .name == "Scoped worker runtime (windows-11-arm)") | .detailsUrl | split("/")[-1]' pr.json)
gh api --allow-escape-sequences "repos/{owner}/{repo}/actions/jobs/$arm_job/logs" > "reports/$arm_job.log"
{
  jq -r '.jobs[].databaseId' windows.json macos.json
  jq -r '.statusCheckRollup[] | select(.workflowName == "compiler correctness" and
    (.name | endswith(" / phase"))) | .detailsUrl | split("/")[-1]' pr.json
} | while read -r job; do
  gh api --allow-escape-sequences "repos/{owner}/{repo}/actions/jobs/$job/logs" > "reports/$job.log"
  artifact=$(sed -nE 's/.*successfully finalized[.] Artifact ID ([0-9]+).*/\1/p' "reports/$job.log")
  gh api --allow-escape-sequences "repos/{owner}/{repo}/actions/artifacts/$artifact/zip" > "reports/$artifact.zip"
done
(cd "$root" && python3 tools/bench/bench_changed.py --base "$base_sha" --candidate "$nightly_sha" \
  --suites compiler-throughput,direct-wasm,clang-wasm --max-count-increase 1 \
  --max-compiler-increase 2 --max-compiler-total-increase 5)
cp "$root/outputs/bench-changed/last.json" team-costs.json
# Build pr-checkouts.json here from the checkout logs as described below.
python3 "$root/scripts/check_release_evidence.py" --reports reports --nightly "$nightly_sha" \
  --team-costs team-costs.json --pr pr.json --pr-checkouts pr-checkouts.json --windows windows.json --macos macos.json > evidence.json
```

Build `pr-checkouts.json` as a JSON object mapping each successful Actions run
ID in the rollup to the commit checked out in that run. Use the checkout log
or the run's source receipt. PR jobs can test the synthetic merge commit,
so the PR head is insufficient to identify their input. Keep those commits
available in the local repository and preserve the captured JSON with the
logs. Run the verifier again if the PR head or any cited run changes.

With `--reports`, the verifier checks its own clean checkout against the
candidate tree. It requires the Windows ARM64 job log to show the recorded
checkout and exactly one successful native team SDK probe. This covers
drain, cancellation and partial startup on that host. Each platform and
Linux phase job needs an exact checkout, matching shard upload and original ZIP digest. Linux must supply 12 unit
shards, four corpus shards and a Wasmtime receipt per architecture from
one attempt. The verifier repeats CI inventory and source checks. Reused
phases without fresh artifacts cannot qualify. Each host must run the
required scoped-team tests exactly once. Both Linux architectures must also
pass the four WASI TCP batch tests. Platform corpus logs must show
the ordered-results example on each assigned backend.

Use a previously tested base commit for `base_sha`. Keep the tool versions
and both Wasm measurements from the same benchmark run. Use the Windows
unit reports to verify regular-file expiry and retry, socket handoff and
resumption, independent TCP progress and Wasm C exports. Also inspect the
dedicated directory adapter step for the cases that need the Node addon.

For a grouped inventory, stay in the capture directory and run
`python3 "$root/scripts/review_release_exclusions.py" evidence.json reports > exclusions.json`.
Inspect `jq '.unit_operations[] | select(.status != "passed")' exclusions.json`
for unresolved operations. A separate addon run needs its own log evidence.
See [the #277 review](../status/exclusions-277.md) for a worked example
with missing jobs and separate evidence for Windows directory tests.

The first run fails if any test exclusions need review. Inspect `.issues`
and save `jq '.skip_review' evidence.json > reviewed.json`. Check each test,
subtest or fixture against its platform requirements. A missing required
operation blocks release even when an exclusion has a reason. For each
legitimate exclusion, fill in the corresponding `justification` with its
scope and supporting evidence. Preserve the order and all other fields.
Repeat the command with `--skip-review reviewed.json`. The review must match
the tree and exact exclusion list. Required scoped-team skips always fail.

Use `--jobs-only` for a preliminary CI tree comparison without artifacts.
Neither mode certifies the release. Review optional job skips, files excluded
before collection, tool compatibility, showcase results and cost reports
separately. Check the whole-file entries in
[`PLATFORM_GAPS`](../../tests/conftest.py) against the frozen tree. These
produce no JUnit skip rows. Windows currently omits six files under `tests/`:

- `test_ci_reuse_tested_inputs.py` uses a POSIX shell and PATH for its fake CLI.
- `test_dir_changes.py`, `test_native_provider_runtime.py` and
  `test_native_provider_integration.py` import the POSIX resource module.
- `test_recipes.py` invokes shell or make through WSL.
- `test_config_benchmarks.py` depends on Go and Zig.

Record the affected operations, reasons and any separate same-host evidence
alongside the reviewed JSON. Download the artifacts before retention expires.
Treat captured logs and the written review as trusted inputs.

### Batch record

Copy this record into each promotion. The integrator verifies that the
candidate and tested trees match before reporting completion.

| Record | Required value |
| --- | --- |
| Identity | Base SHA, nightly SHA, PR head, tree ID, compiler and runner versions |
| Scope | Batch and row, previous behavior, implementation, explicitly deferred items |
| Semantics | Passing fixture, rejecting or trapping control, all engine results |
| Host | OS, architecture, grants, worker or cancellation evidence and any exclusions |
| Costs | Workload, baseline and candidate counts, threshold, unused-feature comparison |
| Outcome | Local logs, CI links, remaining failure or merged SHA, next unblocked row |

For a targeted local check, run the matching suites from the repository root.
Use the normal CI toolchain and retain the output per batch.

```sh
python3 -m unittest discover -s tests -p 'test_task_scope.py'
python3 -m unittest discover -s tests -p 'test_worker_grant_parity.py'
python3 -m unittest discover -s tests -p 'test_ir_verify.py'
python3 -m unittest discover -s tests -p 'test_doc_tests.py'
./crank test docs --docs
./crank test SPEC.md --docs
```

These smoke tests cover existing behavior. Each row also needs the new
positive and negative fixtures described above before it can close.

## After the language release

**A. Performance.** Pin the release as baseline. Run the same inputs and
verify identical output before comparing costs. Collect native retired
instructions and paired wall times against C on each workload. Preserve
the [roadmap target](../../ROADMAP.md#performance) of at most 1.0 times C
on both metrics per workload. Publish raw results, dispersion, compiler
versions, hardware, flags and outliers. Rerun inconclusive timings on a
quiet machine. Track Direct versus Clang Wasm, compiler throughput, startup,
peak memory, code size and competitor workloads separately. A geometric
mean cannot erase a failing row. Keep the standing correctness gates.

**F. Self-hosting.** After A and the original checklist pass, freeze a
reference Python compiler and corpus. Start with the [lexer](../internals/selfhost-lexer.md)
and [parser](../internals/selfhost-parser.md). Prototype indexed tokens,
source spans, per-module arenas and generation-checked IDs for reused slots.
Compare memory, build time and incremental invalidation before choosing
the layout. Migrate checking, lowering and emitters one stage at a time.
Compare diagnostics, IR and artifacts with Python. Require reproducible
successive bootstrap stages before changing the default. Keep a dependency
inventory, a documented bootstrap path and the existing external Clang route.
A standalone assembler, linker and dependency-free native toolchain are
outside this release.
