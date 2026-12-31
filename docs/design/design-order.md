# Design order, interface locks and diagnostic registry

Status: partly built.

- Built: the diagnostic registry of section 3 is in force: `tests/test_diagnostic_registry.py`
  compares it with the compiler. The status of each design is on its own page.
- Not built: some codes that the registry reserves. The order of work below is replaced by the
  [roadmap](../../ROADMAP.md#phases-ahead).

Written 2026-12-10 as a cross-check of six phase designs against the project principles and the
roadmap of that day. The branch names record where the designs were written.

| Id | Design | Branch | ROADMAP phase |
| --- | --- | --- | --- |
| D1 | the traits and closures design, never merged; now SPEC.md "Static traits" and [closures](closures-design.md) | `docs/design-traits` | 3 |
| D2 | docs/design/handles-design.md (slabs, pools, boxes, stored views) | `docs/design-handles` | next actions 5, 3 |
| D3 | the first library design, never merged; now SPEC.md "Host capability tokens" | `docs/design-stdlib` | 2, 3 |
| D4 | docs/design/concurrency-design.md (structured tasks, `task_scope`) | `docs/concurrency-design` | 4 |
| D5 | docs/design/interop-design.md (C layer, WASI, components, `vendor:` packages) | `docs/interop-design` | 5 |
| TE | docs/design/typed-errors-design.md (error enums, `E!T`) | `docs/typed-errors-design` (implementation `feat/typed-errors`) | - |
| D6 | the tooling and self-hosting plan, never merged; now [tooling](tooling-design.md) | `docs/design-tooling` | 6 |

`Dn.m` below means slice `m` of the implementation plan in design `n`.
D4 was first written on `docs/design-concurrency` (65a0f03, `scope`/`spawn`
with `using Spawn`). That design is **superseded** by the one on
`docs/concurrency-design`, which keeps decisions D4-1 to D4-7 where they
still apply and lists each kept, changed or dropped point in its section 10.
Slice numbers `D4.n` below refer to the superseded plan; the new plan's
slices are C0-C8, and C1-C3 need neither X1 nor D3.1 because capabilities
and the executor are explicit arguments.

D5 was first written on `docs/design-interop` (1b1ae1e). That branch is
**superseded** by `docs/interop-design`, which merges it, keeps it as
appendix A of docs/design/interop-design.md and lists every change in its section 7.
Slice numbers `D5.n` below refer to the D5 plan (appendix A); the new
plan's slices are C1-C6, V1-V2 and W1-W4.

`X1` is a slice no design owns yet: several contexts per function
(`using A, B`), which D4 names as a prerequisite and D3 leaves out.

## 1. Dependency order

```text
now ──┬─ D6.0 D6.1 D6.3 D6.5 D6.7 D6.9 D6.11      (tooling groundwork, no language change)
      ├─ D2.1 → D2.2 → D2.3                      (binary-trees path)      D2.4, D2.5, D2.6 independent
      ├─ D1.1 → D1.2 → D1.3 → D1.4               (static traits, no backend change)
      ├─ D5.1 → D5.2 → D5.3 → D5.4 → D5.5, D5.6  (C layer, native only)
      └─ D3.1 → D3.2 → D3.3 → D3.4 → D3.5 → D3.8 (host tokens, files, process)
                 D3.6, D3.7 pure library, beside D3.2-D3.5

D1.3 ───────────────► D3.10 generic sort and binary_search
D1.5 (indirect call) ► D1.6 dyn, D1.7 closures
D3 Option type ─────► D2.7 niche layout, D5.7 option<T>
D3.1 ───────────────► D4.1 (Spawn minted from Host), D5.7-D5.9, D6.10
X1 ─────────────────► D4.1; D3 and D5 code that needs two contexts
D3.4 ───────────────► D5.8 (same host adapters), D4.6 (Wasm host contract)
D2.1-D2.3, D2.5 + D3.1-D3.8 ► D6.14+ (resolver, checker, lowering, emitters)
D6.3 ───────────────► D6.4, D6.6          D6.7 ► D6.8          D6.9 ► D6.10
D4.1 → D4.2 → D4.3 → D4.4 → D4.5 → D4.6;  D4.7, D4.8 additive
D4 ─────────────────► WASI 0.3 async interfaces in D5 (not designed)
```

Blocking facts behind the arrows:

- **D3.10 needs D1.1-D1.3 only**, for the `Ordered` bound. D2 does not block
  sorting or searching; the concrete `sort_u64`/`sort_keys` forms (D3.9)
  need neither.
- **Self-hosting consumes D2 and D3.** D6.11-D6.13 (lexer, parser, harness)
  run on today's library. D6.14+ needs `Slab`/`Id` and `Pool`/`Handle`
  for the AST and type graph (D2 section 5) and D3 stage 1 for files,
  arguments, formatting and interning. D1 is not required: symbols are `u32`.
- **D5 splits.** The C layer (D5.1-D5.6) depends only on today's native
  interop. The component layer (D5.7-D5.9) needs D3 tokens, because WIT
  resources are those tokens (lock 2).
- **D4 is last** of the language designs: it needs X1, a `Host`-minted
  `Spawn` (section 4, item 3) and thread-safe runtime variants, and it adds
  rows to its type table for every D2 and D3 type (item 6).
- **Original ROADMAP entry criterion (superseded).** Phase 2 was to start
  after the performance close-out. The current roadmap places performance
  after phase E; D3.1 changes `main` and `IO` (D3-6).

### First wave (can start now, in parallel worktrees)

| Slice | Touches | Note |
| --- | --- | --- |
| D6.0 timing receipt, D6.1 `crank fmt` | script, new module | D6.2 (format the tree) waits for a quiet point: it conflicts with every open branch |
| D6.3 IR `loc`, D6.5 Wasm `name` section | `crank_lang/ir/ir.py`, `crank_lang/backends/shared/wasm_binary.py` | debug-info groundwork |
| D6.7 checker index sink + LSP | `crank_lang/frontend/frontend.py` (sink), new module | records the latency that decides per-module reuse |
| D6.11 self-host lexer parity | `selfhost/` | |
| D2.1 `Slab`/`Id`, checked | `crank_lang/frontend/frontend.py`, backends | no proof yet; counts unchanged |
| D1.1 traits, static | `crank_lang/frontend/frontend.py`, new `crank_lang/frontend/traits.py`, `crank_lang/ir/ir.py` | no backend change |
| D5.1 `extern "C" type` | `crank_lang/frontend/frontend.py`, `crank_lang/backends/c/backend.py` | native only |
| D3.7 `core.str`, `core.intern`; D3.6 `slice_writer`/`buf_writer` part | `core/*.crk` | pure library; stream `Writer` waits for D3.1. X1 needs a design note first |

D2.1, D1.1, D5.1 and D6.7 all edit `crank_lang/frontend/frontend.py`. Release them to review
one at a time in that order; the others stay draft and rebase.

## 2. Interface locks

Owner-approved. A slice that needs to break one stops and asks.

1. **Handles are provenance-checked, never counted.** Safe code holds no raw
   address. A link is an `Id` proven by its slab brand, a `Handle` checked by
   generation, a `Box` with one owner, or a view checked by origins. No
   reference count exists anywhere in the runtime. A check is removed only
   with a proof recorded in SPEC.md.
2. **Capabilities are explicit host tokens.** Every host operation takes a
   token that descends from the `Host` argument of `main`; no function
   returns a token from nothing and no global holds one. Tokens are affine,
   private-field values; rights only shrink. WASI and Component Model
   resources are these tokens (`own<R>` is the owner, `borrow<R>` a loan),
   not a second mechanism. This covers `Spawn` and any future process or
   network capability.
3. **Static dispatch is the default.** Traits specialise; dynamic dispatch
   needs `dyn` in the type and `dyn(...)` at creation. Operators never call
   user code.
4. **Closures are explicit.** Captures are listed with their mode. A closure
   or `dyn` view never outlives a capture's origin (E230) and never
   allocates implicitly; owning erasure names its allocator (E231).
5. **C interop only behind `extern "C"` and lexical `unsafe`.** Raw pointers
   do not appear in safe signatures (E214). The C layer is native only
   (E212). Errors and closures do not cross the C boundary.
6. **Arenas are thread-affine.** (Amendment proposed by the new D4, section 3,
   not yet approved: an arena never moves to another task but may be lent
   `mut` to exactly one task for the rest of a `task_scope`. Slice C4 waits
   for the owner's answer.) An `Arena`, an `Allocator` and any owner
   with arena provenance stay on the task that created them. Channels carry
   only owned, default-domain values. Tasks may borrow from the enclosing
   scope (shared, or `mut` to one task) because `scope` is lexical and joins
   before exit; D4 accepts this and the owner approved it (section 5, D4-2).
7. **Self-hosting consumes D2 and D3**, uses no `unsafe`, and keeps the
   Python compiler as oracle until the S1/S2 fixpoint.
8. **The LSP calls the real checker.** `SemanticSession` reuses only an
   unchanged whole program today, so every edit is a full check. Per-module
   session reuse is a required follow-on, scheduled by the D6.7 measurement.
9. **Standing rules.** Every slice lands on all four backends with
   differential tests and a benchmark under the count gate, and changes no
   count in programs that do not use it.

## 3. Diagnostic code registry

Codes in the tree today (`rg -o "E[0-9]{3}" *.py`): E001-E004, E101-E108,
E110-E112, E120-E122, E130, E140, E150, E151, E160, E170-E172, E180-E185,
E190-E193, E199, E201-E207, E210-E212, W001, and E290-E294 on
`feat/collections`; traps R001-R006, R010, R099. `selfhost/parser.crk` uses
E900. D1, D2 and D4 each proposed E220 onwards; the ranges below remove the
overlap. A design takes new codes only from its own range.

| Range | Area | Assigned | Change |
| --- | --- | --- | --- |
| E140-E149, W140-W149 | capabilities and host (D3) | E141-E144, W140 | none (E140 exists) |
| E210-E219 | C and component interop (D5) | E213-E219 | none (E210-E212 exist) |
| E220-E239 | traits and closures (D1) | E220-E238 | none; E237 is a field without `Equal` in an impl from fields; E238 a hand-written `task.Givable` or `task.Shareable` impl |
| E240-E249 | handles, boxes, stored views (D2) | E240-E243, E245 | was E220-E225 |
| E250-E269 | superseded D4 (`docs/design-concurrency`) | none | **superseded**; left unassigned so old notes keep their meaning |
| E270-E279 | context sets (X1) | none yet | reserved |
| E280-E289 | sticky allocation (`docs/design-sticky-alloc`) | none | withdrawn: owner decision "one failure rule" drops deferred failure |
| E290-E299 | collection imports (`feat/collections`) | E290-E299 | new; E296 (invalid `[collections]` table) is owned here, and `docs/tooling-design` only refers to it. E297-E299 are files for one target (language-gaps 4.7) |
| E300-E309, W300-W309 | concurrency (D4, `docs/concurrency-design`) | E300-E308, W300 | new; replaces E250-E269 |
| E310-E319, W310-W319 | typed errors (TE, `docs/typed-errors-design`) | E310-E316 | E317 released: C exports return error enums. W310 was never used; W311 went with the bridge it reported |
| E320-E329 | interop: Wasm imports, foreign inputs, vendor packages (D5, `docs/interop-design`) | E320-E325 | new; moved from E310-E319, which typed errors owns. D5 also holds E213-E219 |
| E330-E339, W330-W339 | cleanup (`docs/cleanup-design`) | E330-E334, W330 | new |
| E340-E349, W340-W349 | text formatting (`docs/text-format-design`) | E340-E343 | new; E344, E345 and W340 are not used |
| E350-E359 | field layout (SPEC.md "Field alignment") | E350 | new; E350 is an invalid `align(N)` |
| E360-E369, W360-W369 | generics and function values (`docs/generics-design`) | E360-E364, W360, W361 | new |
| E370-E379, W370-W379 | unsafe model (`docs/unsafe-model-design`) | E370-E379, W370, W378-W379 | new |
| E380-E389, W380-W389 | numerics (`docs/numerics-design`) | E380-E389, W380 | new |
| E390-E399 | iteration | none yet | reserved |
| E410-E419, W410-W419 | permissions and effects (SPEC.md "Permissions per library"; `docs/design/capability-effects-design.md`) | E410, E414 | new |
| E700-E719, W700 | language gaps (`docs/language-gaps`) | E700-E712, E715-E719, W700 | new; E710 and E711 are function values (SPEC.md); E712 is a function that calls itself on every path; E713 and E714 are stored views (D2, `feat/stored-views`) |
| E713-E714 | stored views (D2, `feat/stored-views`) | E713, E714 | new; with E245 |
| E720-E739 | kernel suitability (`docs/kernel-suitability`) | E720-E730 | new |
| E740-E749 | resource profiles | E740 | new; E740 is a `base:` module reaching a hosted intrinsic |
| E750-E751 | trap handler (`docs/language-gaps` 4.6) | E750, E751 | new; moved from E713-E714 |
| E752-E754 | field patterns (`docs/language-gaps` 4.3) | E752-E754 | new; E752 unknown or missing field, E753 field bound twice, E754 fields taken out of a borrowed value |
| E760-E769 | atomics (`docs/atomics-design`) | E760-E768 | new |
| E800-E819, E823, E824 | packages and tooling (D6, `docs/tooling-design`) | E800, E802, E805-E818, E823, E824 | E801, E803 and E804 released to the free pool; E806-E808 take the `crank fix` warnings from E297-E299; E818 is retired with the `.uni` extension |
| E820-E822 | checked item documentation | E820, E821, E822 | opt-in documentation tooling |
| E900-E909 | self-hosted compiler limits | E900 | none |
| R011 | stack overflow trap (`docs/language-gaps` 4.6) | R011 | new |
| R020-R029 | superseded D4 concurrency traps | none | **superseded**; the new D4 has no deadlock trap (no channels) |
| R030-R039 | unsafe model raw access traps (`docs/unsafe-model-design`) | R030-R035 | new; moved from R020-R025, which the superseded D4 used |

| Design | Codes |
| --- | --- |
| D3 | E141 capability constructed, zeroed, cast or compared outside `core.host` (later `IO {}`); E142 `Writer` leaves scope without `flush` or `move`; E143 invalid `main` signature; E144 capability in element storage; W140 deprecated `IO {}` |
| D5 | E213 invalid C layout; E214 raw pointer outside `unsafe` or in a safe signature; E215 invalid callback; E216 `take`/`give` contract violation; E217 WIT construct with no mapping; E218 nullable pointer used where a non-null pointer is required; E219 `c.errno()` not directly after the foreign call it reports on; E320 malformed or duplicate `extern "wasm"` import; E321 user Wasm import on an engine that cannot supply it; E322 foreign bitcode does not match the pinned compiler, target or data layout, or is supplied without `--native-lto`; E323 vendor manifest invalid, or a listed input is missing, unlisted or has the wrong hash; E324 generated bindings do not match their recorded header, compiler or flags ; E325 C export signature or symbol that C cannot have|
| TE | E310 malformed error enum; E311 `try` would change the error type; E312 `fail` argument is not a value of the function's error type or of an enum it includes; E313 `E!T` where E is not an error enum; E314 `catch` block can fall through, or the binding escapes; E315 invalid `via` target; E316 `!T`, or `fail` with a string |
| D1 | E220 malformed trait or impl; E221 impl signature mismatch; E222 missing or extra impl method; E223 type does not implement trait; E224 ambiguous method; E225 operation not provided by bounds; E226 conflicting impls; E227 orphan impl; E228 not object-safe; E229 local missing from capture list; E230 closure or `dyn` view outlives a capture's origin; E231 erased owning closure or `dyn` needs an allocator; E237 field or payload without `Equal` in `impl Equal for T from fields`; E238 hand-written `impl task.Givable` or `impl task.Shareable` |
| D2 | E240 id not of this slab or brand ambiguous (was E220); E241 stored value links outside its slab or arena (E221); E242 id used after slab cleared, moved or destroyed (E222); E243 ids cannot be stored here (E223); E245 view-carrying record mutated (E225) |
| Collections | E290 malformed collection import, including a selective form; E291 unknown collection; E292 module is not part of `base:`; E293 namespace conflicts with a declaration, a selected name or another namespace, or a local shadows it; E294 namespace used as a value, or `ns.Type` names an unbound namespace; E295 a function called on a value (calls are qualified); E296 invalid `[collections]` table in `crank.toml`; E297 a module without a file for the selected target, or an entry file for another one; E298 two files of a module for one target; E299 files of one module with different interfaces |
| D4 | E300 `spawn` outside a `task_scope` block or naming a scope not in lexical scope; E301 `spawn` of anything but a direct call to a named function; E302 spawned function declares `using C`; E303 `Task(T)` handle or `task.Scope` escapes its block; E304 `spawn` argument not copyable, moved, a read-only view, an exclusive `mut` lend nor a capability, or not `task.Givable` (the message names the field that holds a C pointer or `CFn`); E305 spawned function reaches an `extern "C"` function not declared safe for concurrent calls; E306 ignored `task_scope` result; E307 `return`, `break` or `continue` leaving a `task_scope` block; E308 (reserved, slice C2) place lent `mut` to a task of a failed scope read before reassignment |
| D4, superseded | E250 `spawn` outside `scope` (was E220); E251 `scope` requires `using Spawn` (E221); E252 `Task` leaves its scope (E222); E253 value borrowed by a task until scope end (E223); E254 type cannot be moved into or lent to a task (E224); E255 unshareable context or foreign call in a spawned function (E225); E256 atomic needs explicit ordering (E226); E257 invalid ordering (E227); E258 `Atomic` copied, moved, returned or passed `mut` (E228); E259 needs the Wasm threads profile (E229); E260 borrowed or arena provenance crosses a task boundary (E230); R020 deadlock trap (was R010) |
| D6 | E800 invalid `crank.toml` outside `[collections]`; E802 lock missing, stale or a file digest differs; E805 `unsafe` or `extern` in a pinned root not listed in `allow-unsafe`, or C inputs of one not listed in `allow-c`; E823 a bad `c-inputs.toml`; E824 no system library or object that fits it; E806 retired (a selective import of a bundled module is E203); E807 retired (`export` on a type is E002); E808 retired (`value.method()` is E295); E809 invalid profile, target or profile and backend combination; E810 `bounded` without a valid memory limit, or conflicting limit flags; E811 `vendor.toml` invalid or a vendored file digest differs; E812 vendor binding has no artifact for this target or backend; E813 invalid test declaration; E814 test context not grantable under the profile; E815 `core:testing` reachable from a non-test entry point; E816 `crank fix` left a site unchanged; E817 `--reproduce-check` found differing artifacts. E801, E803 and E804 are released |
| E820 | Checked item documentation does not immediately precede a top-level declaration |
| E821 | Checked documentation link is missing, ambiguous or inaccessible |
| E822 | Checked documentation substitution requires a visible scalar or string constant |
| Atomics | E760 `atomic.AtomicCell(T)` with an unsupported `T`; E761 copy or `clone` of a cell; E762 ordering not a compile-time `atomic.MemoryOrder` constant; E763 ordering not valid for the operation, or a non-safe ordering outside `unsafe`; E764 cell value accessed other than through `base:atomic`; E765 raw pointer to a cell; E766 cell not lock-free on the target; E767 `base:atomic` in the kernel target or mixed with `vendor:linux` marked accesses; E768 cell in an `extern "C"` signature or C-ABI record field; E769 reserved |

These registered codes are raised by nothing. A retired code was raised once and
its number is not given to another meaning. A reserved code belongs to a design above
that has not built its check; the commit that raises it takes it out of this table.

| State | Codes | Reason |
| --- | --- | --- |
| retired | E224 | an ambiguous method: `value.method()` is E295, so a call always names its trait |
| retired | E394-E396 | `mut` results follow the E715 pin rule |
| retired | E806-E808, E818 | `crank fix` warnings on spellings that are errors now |
| retired | W140 | the `IO {}` literal |
| retired | R008 | `sqrt` of a negative number, before `float.sqrt` |
| reserved | E142 | capabilities (D3) |
| reserved | E308 | structured tasks, slice C2 (D4) |
| reserved | E315 | `via` targets (TE) |
| reserved | E362-E364, W360, W361 | generics and function values |
| reserved | E372, E373, E376 | unsafe model |
| reserved | E381, E383, W380 | numerics |
| reserved | E716, E718, E719, E750, E751, W700 | language gaps |
| reserved | E722-E730 | kernel suitability |
| reserved | E766 | atomics |
| reserved | E809, E811-E815 | packages and tooling (D6) |

Codes assigned before the design ranges, one row each. The test
`tests/test_diagnostic_registry.py` fails when a code used in a non-test
Python source has no row here and falls in no "Assigned" cell above, and when a
registered code that no source raises is missing from the table above or a code in it is raised.

| Code | Meaning |
| --- | --- |
| E001 | unexpected character, invalid string escape or malformed `0x` or `0b` number |
| E002 | parser expected a specific token or an identifier |
| E003 | source, type or expression nesting exceeds the prototype limit |
| E004 | bounded Crank parser exceeded its input, node, edge, parameter or argument limit |
| E101 | unknown name, or unknown `base:c` operation |
| E102 | unknown type |
| E103 | type mismatch, including a non-pointer given to a pointer operation |
| E104 | reserved or duplicate declaration name |
| E105 | function or closure may finish without returning a value |
| E106 | `break` or `continue` outside a loop |
| E107 | record has no such field |
| E108 | wrong number of arguments, or an unsupported call form |
| E109 | `break` or `continue` names no enclosing loop |
| E110 | mutation of an immutable binding, read-only property or read-only projection |
| E111 | `mut` alias in an untyped `let`, or `mut` outside call arguments |
| E112 | overlapping access to one collection, or mutation of a collection being iterated |
| E113 | loop label already used by an enclosing loop |
| E114 | label does not precede a `while` or `for` loop |
| E120 | view embedded in a record, array or error union |
| E121 | recursive value type with no finite size |
| E122 | unsupported `Buffer` element, or a view of an owning element without a storable pointee |
| E130 | generic type or comptime argument misuse, or a type used as a value (also a Direct Wasm `ptr` cast with no lowering, see below) |
| E140 | unknown context, or a call whose `using` context is not bound |
| E150 | invalid `defer`: not a call, or the deferred call propagates an error |
| E151 | unhandled error union, or `try` on a value that is not an error union |
| E160 | use that would copy an owner, such as an owning closure or the value of an array `repeat` |
| E170 | local reference or result that holds a view: bound with `let` required |
| E171 | slice or view does not refer to live, stable backing storage |
| E172 | borrowed result, arena or allocation authority used where its provenance rules forbid; also a value a task holds used before its join, naming the field that makes it not `task.Shareable` |
| E180 | array length uses a non-integer or non-comptime parameter, or `repeat` fills a length that is not a constant |
| E181 | compile-time value outside its proven range, or an array `repeat` that writes out too many values |
| E182 | unsatisfied or unprovable compile-time `where` constraint |
| E183 | storage, type arguments or a chain of copies nests too deep, or owner analysis exceeds its work budget |
| E184 | key policy does not declare `hash` and `equal` exactly once |
| E185 | key-policy function has no checked body |
| E190 | malformed enum declaration (no variants, or parentheses on a payload-free variant), an unknown variant, a variant built with a missing or extra payload, a match on an enum out of scope, or patterns of one arm that bind different names or types |
| E191 | duplicate `match` arm, or a variant named twice in one arm |
| E192 | non-exhaustive `match` |
| E193 | value cannot be printed: a field or variant payload is not printable |
| E199 | unsupported expression |
| E201 | import cycle, or import nesting beyond 128 modules |
| E202 | module file not found |
| E203 | import form not supported: non-selective import, or an import without file-based compilation |
| E204 | name the module does not export to this importer, or removed host builtin |
| E205 | local name shadows a module symbol |
| E206 | private enum variant or context field |
| E207 | identifier reserved for compiler-generated names |
| E208 | import of a `core:` module whose runtime the target platform does not have |
| E209 | Wasm import of `core:process`, or import of `core:net` under WASI Preview 1 without `--wasi-socket` or `--wasi-requests`, freestanding Wasm or component builds |
| E210 | invalid `extern` ABI, C signature conflict or native allocator descriptor |
| E211 | foreign call outside a lexical `unsafe` block |
| E212 | C interop or native allocator on a non-native target |
| E232 | closure capture mode not available, or copy-capture of an owner |
| E233 | parameter takes only a closure literal or named function, a `ref fn` template limit, or an escaping closure that depends on a compile-time parameter |
| E234 | closure or function argument does not match the parameter's function type |
| E235 | duplicate capture, or a capture that is not a local of the enclosing function |
| E236 | name internal to the closure lowering used in source |
| E238 | `impl task.Givable` or `impl task.Shareable` outside a module that ships with the compiler: both are derived from the fields |
| E246 | `slab_reserve` element type not copyable |
| E247 | slab operation applied to a value that is not a `Slab` (or a `Buffer` where required) |
| E248 | `id_index` applied to a value that is not an `Id` |
| E249 | `Id` used as a number |
| E309 | task-scope or `time` form outside the slice implemented so far |
| E331 | `MustConsume` value destroyed implicitly on a normal exit, or a host token (`File`, `DirectoryAccess`) left open on any exit, error paths included |
| E334 | `MustConsume` marker on a type that is neither an owner nor a host token |
| E340 | format of `format.write` is not a string literal |
| E341 | placeholders and values of `format.write` differ in number |
| E342 | brace in the format of `format.write` that is no `{}`, `{{` or `}}` |
| E343 | value of a type that `{}` cannot write |
| E390 | `for` over an `Iterable` type that iterates a named place |
| E391 | `for mut` without `MutableIterable` in scope, or over a type parameter |
| E392 | type has no such associated type |
| E393 | `mut` return without exactly one `mut` parameter to borrow from, or place not rooted there |
| E394-E396 | retired: `mut` results follow the E715 pin rule, not place expansion |
| E397 | trait impl disagrees with its trait about returning `mut` |
| E400 | type mismatch involving a distinct type |
| E401 | distinct type member private to its declaring module |
| E402 | generic distinct type (not supported yet) |
| E403 | operation not exportable from a distinct type, or listed twice |
| E404 | operator, indexing, iteration or `match` on a distinct type |
| E405 | builtin applied to a value of a distinct type |
| E410 | library reaches a host use that its `[permissions]` list does not allow, or code the check has no entry for |
| E414 | bad `crank.toml`: an unknown table, permission or library, a malformed line, or a module without one certain owner |
| E717 | expected trap of a `test` is missing or is not a code every backend reports |
| P001 | freestanding profile violation in a reachable function |
| R001 | interpreter resource limit exceeded: steps, call depth or output (64 KiB) |
| R002 | integer overflow, or non-finite float converted to an integer |
| R003 | no runtime binding, or malformed borrowed-result reference (interpreter internal) |
| R004 | index or range outside its backing storage |
| R005 | division by zero |
| R006 | invalid enum payload access |
| R007 | shift or rotate count outside the width of its type |
| R008 | retired: `sqrt` of a negative number, before `float.sqrt` |
| R009 | identity tokens exhausted |
| R010 | assertion failed |
| R012 | a C caller passed a null pointer with a length other than 0 to a C export |
| R013 | a C export was called during a foreign call of the same thread |
| R099 | unsupported runtime expression or unknown operator (interpreter internal) |
| W001 | unsupported lowering on Direct Wasm; never a silent fallback |

Codes found with two unrelated meanings, not renumbered: E130 (generic
type misuse in `crank_lang/frontend/frontend.py` and `crank_lang/frontend/generic_data.py`; a `ptr` raw cast with no
Direct Wasm lowering in `crank_lang/backends/direct_wasm/direct_wasm.py`), E214 (raw pointer in an export, per
D5; `--wasi` needs `--target wasm` and the hosted profile in
`crank_lang/backends/shared/wasi_target.py`), E216 (`take`/`give` contract, per D5; `--wasi` needs a
`main` function in `crank_lang/backends/direct_wasm/direct_wasm.py` and `crank_lang/backends/shared/wasi_target.py`) and E320 (`extern
"wasm"` import, per D5; `--foreign-bitcode` needs a native target in
`crank.py`, `crank_lang/backends/c/backend.py` and `crank_lang/backends/c/native_build.py`).

E120 (narrowed) and E121 (relaxed) keep their numbers in D2. D4's
"unreadable after a failed scope" rule (D4-4) takes E308 when slice C2
specifies it.

## 4. Cross-design inconsistencies

"Applied" means the design branch carries the fix. The rest need the
design's author or the owner.

| # | Inconsistency | Fix |
| --- | --- | --- |
| 1 | D1, D2 and D4 all claimed E220 onwards | Registry above. **Applied** to D2 and D4; D1 now cites the registry |
| 2 | D3 section 6 and its principles check named WASI preview 1; D5 targets preview 2 | One interface: WASI 0.2 (preview 2) resource shapes define the tokens. Core modules lower through `wasi_snapshot_preview1` only until D5.8, because Node's `node:wasi` runs preview 1 only; the interim is a recorded departure. **Applied** to D3 and D5 |
| 3 | D4 mints authority from nothing: `spawn_pool(4)` in a `main()` without `Host` (breaks lock 2) | `Host` gains `threads: Threads`; `spawn_pool(host.threads, n)`. `spawn_inline()` needs no token: it grants nothing. **Applied** to D4 |
| 4 | D3 passes tokens as parameters and keeps one `using` context; D4 requires `using IO, Spawn`; D5 adds one context per WIT interface | X1: `using` takes a set, one hidden pointer per declared context, erased when unused. Until X1, pass tokens as parameters, which is already the D3 default. Owner decision X-1 |
| 5 | D2 section 5 stores `Handle(Type)` in slab and pool elements and `Buffer`s, and puts a `Slab` in a record field, but H1-H6 covered neither | New rule H7: a `Handle` has no brand and may be stored anywhere a copyable value may; `Id` stays under H5; a slab in a field is branded by its place path. **Applied** to D2 |
| 6 | D4's type table has no rows for D2 and D3 types | Add: `Slab`/`Pool`/`Box` (default domain) are owners; `Handle` is copyable and checked on use; `Id` crosses only as an argument beside a loan of its slab in the same `spawn`, never through a channel; view-carrying records follow the view row; arena references never cross; host tokens are owners (`mut` to one task). D4 edit |
| 7 | D4 states "no closures or function values"; D1.5-D1.7 add them | `spawn` keeps taking a named call. Spawning a closure is a later slice and must apply E230 and the type table to every capture. Note in D4 |
| 8 | D5's native "C shim to POSIX" for WASI and D3's native POSIX lowering are two host layers | One adapter family per backend: the D3 `host_*` intrinsics. D5.8 maps WIT worlds onto them. D5 edit; answers D5-2 |
| 9 | D5 says "`IO` becomes the `wasi:cli` capability"; D3 makes `IO` a private-field context bound by `stdio(host)` | Same thing, D3's wording governs. **Applied** to D5 |
| 10 | Three optional types: D2 `enum Child { None, Some(Id) }`, D5 a generated two-variant enum for `option<T>`, none in D3 | One `core.option.Option(T)` in D3 stage 1. The D2.7 niche applies to `Option(Id(T))`; D5 maps `option<T>` to it |
| 11 | Typed errors: D3 leaves them open, D5 invents `Result(T, E)`, D6's resolver must match `not found` | One error design before D3.2 fixes the error table; see D3-1 |
| 12 | D1's examples used a generic record named `Box(T)`; D2 makes `Box(T)` a built-in owner | D1's example renamed `Wrapper(T)`. **Applied** to D1 |
| 13 | D6 listed "growable arenas for AST/IR" and "a real `IO` capability" as prerequisites; D2 section 5 and D3 specify slabs, pools and `Host` tokens | **Applied** to D6 |
| 14 | D3 reads `CC` but puts process spawning out of scope; a self-hosted driver must run clang | S1/S2 gates compare emitted C; a script runs clang. A process capability is a later `Host` token, named `Exec` so it does not collide with D4's `Spawn` |
| 15 | D6.10 fetches git dependencies; D3 has no network capability | `crank deps lock` stays a Python tool until a network token is designed; builds never fetch |
| 16 | D4.6 (`env.task_spawn`), D3.4 (preview 1 imports) and D5.8 (components) each change the Wasm host contract | One HOST-ABI.md revision per slice, in the order D3.4, D5.8, D4.6; threads stay a core-module profile until WASI standardises them |

Shared terminology, to use in every design and in SPEC.md:

| Term | Meaning | Not |
| --- | --- | --- |
| token | an affine host capability value (`Dir`, `Stream`, `Threads`) | "handle" (D3 and D5 use it for the `i32` inside; call that a descriptor index) |
| context | a value bound by `with` and required by `using` | a token passed as a parameter |
| `Handle(T)` | a generation-checked pool link (D2) | host or resource handles |
| brand | the slab an `Id` indexes | origin |
| origin | the place a view, closure or `dyn` borrows from | brand; provenance |
| provenance | the allocation domain (arena or default) an owner depends on | origin |
| `Ordering` | result of `Ordered.cmp` (D1) | atomic memory orderings (D4): name that type `MemoryOrder` |
| `spawn` | start a task (D4) | start a process (`Exec`) |

## 5. Decisions (accepted 2026-12-10)

The owner accepted every recommendation below on 2026-12-10; each row is now
the decision. Each names the principle (P1-P8) that decides it.

**D1 traits and closures**

| # | Question | Decision |
| --- | --- | --- |
| D1-1 | Operator overloading | No. Operators keep built-in meaning; user ordering is `a.cmp(b)` (P5) |
| D1-2 | `Copy` marker bound, associated constants | Defer until a library slice needs one; bounded `T` stays possibly owning (P1) |
| D1-3 | Owning `dyn` and erased closures | Defer; when added they take an explicit allocator, E231 (P5) |
| D1-4 | Dictionary-passing instances | Specialise always, without a limit on the number (docs/status/completeness.md, section 6) (P4, P8) |
| D1-5 | `impl Trait` infers one type argument | Accept as a recorded departure limited to unnameable closure types (P5) |

**D2 handles**

| # | Question | Decision |
| --- | --- | --- |
| D2-1 | Keep `pool_id` (16 bytes) or drop it (8 bytes) | Cleanup in release, assert in the debug profile. A foreign handle is a logic error, not undefined behaviour (P1), and 8 bytes follows the common slot-map layout (P7). Confirm with `pool-churn` counts (P8) |
| D2-2 | Infer brands or require `in name` everywhere | Infer inside a module, spell on exports, as view origins work today (P5 at the boundary) |
| D2-3 | Infallible `slab_push` after an exact reserve | Not until D2.3 measures the remaining compare. If added, the capacity test is removed only by a recorded proof (P2) |
| D2-4 | `Handle` storage rule H7 | Accept: checked at every use, so no containment rule is needed (P1) |

**D3 standard library and capabilities**

| # | Question | Decision |
| --- | --- | --- |
| D3-1 | Typed error codes instead of strings | Yes, as one error-enum design shared with D5 `result<T, E>` and the D6 resolver, decided before D3.2 fixes the error table (P5, P7) |
| D3-2 | Rights as comptime type parameters | Defer until D1 lands; the run-time mask mirrors WASI descriptor flags (P7) and costs one test (P4, measured by `file-index`) |
| D3-3 | Windows, seek, memory-mapped files | Out of scope; record as not designed (P8) |
| D3-4 | WASI version | WASI 0.2 is the interface; preview 1 imports are an interim lowering removed at D5.8 (P7) |
| D3-5 | `print` stays capability-free | Accept as a diagnostic channel only, as HOST-ABI.md states; freestanding keeps rejecting it (recorded exception to P5) |
| D3-6 | Start D3.1 before the performance close-out ends | Original decision: after the performance close-out. Superseded by the 2026-12-18 roadmap order |

**D4 concurrency** (decided on the superseded design; the new D4 on
`docs/concurrency-design`, section 10, keeps D4-1 to D4-6 in substance and
defers D4-7 with atomics; D4-3's lock 6 wording needs the amendment noted in
section 2)

| # | Question | Decision |
| --- | --- | --- |
| D4-1 | Threads first, no `async` | Accept; revisit for WASI 0.3 with evidence (P8) |
| D4-2 | Tasks borrow from the enclosing scope, read-only or `mut` to one task | Approved: the lexical scope joins before exit, so origins prove it with no annotation and no reference count (P1, lock 1) |
| D4-3 | Move a whole arena to another task | No; thread-affine stays (P1) |
| D4-4 | Places lent `mut` to a cancelled task are unreadable on the error path | Accept the conservative rule; soundness argument in SPEC.md before D4.5 (P1, P3) |
| D4-5 | Wasm thread creation through a host import | Accept as a recorded departure, wasi-threads shape (P7) |
| D4-6 | `Spawn` minted from `Host` | Yes (lock 2); section 4, item 3 |
| D4-7 | Atomic arithmetic wraps | Accept; C11 semantics, documented as the one non-trapping arithmetic (P7) |

**D5 interop**

| # | Question | Decision |
| --- | --- | --- |
| D5-1 | Admit `bool` fields or force `u8` | Admit with the checked load; `_Bool` is the C ABI type (P7) and the check keeps safe code defined (P1). Authors who want no check write `u8` |
| D5-2 | Native WASI: own shim or a linked WASI host | Shim, and it is the D3 host adapter, not a second one. Wasmtime in CI is the conformance reference (P3) |
| D5-3 | Unions and bitfields | Excluded; `bindgen` reports them as skipped (P1) |
| D5-4 | Body-less `extern "C" type` versus a single `Opaque` | Typed handles; `c.Opaque` stays for untyped `void *` (no run-time cost) |
| D5-5 | Prebuilt bitcode archives | Sources only in V1 and V2; prebuilt bitcode when a real closed input needs it; E322 specified either way |
| D5-6 | Reentry marker on non-LTO calls | Kept unconditionally; LTO removes it when provably dead |
| D5-7 | Vendor manifest format | JSON until D6 fixes a project configuration format |
| D5-8 | WASI 0.1 first | Yes: 0.1 first, 0.2 by adapter, native canonical ABI last; refines D3-4 (preview 1 stays the lowering until W3) |

**D6 tooling and self-hosting**

| # | Question | Decision |
| --- | --- | --- |
| D6-1 | When to build per-module session reuse | Measure in D6.7; above about 200 ms on the 10k-line program it moves ahead of D6.8-D6.10 (P8) |
| D6-2 | Debug quality at `-O3` | Accept `#line` limits; `--debug` never changes optimisation or counts (P4, P6) |
| D6-3 | Refactor the Python checker's pass order for span parity | Decide at D6.14 entry from the first mismatch report (P8) |
| D6-4 | Bootstrap seed; version ranges | Seed is the Python compiler at a pinned commit, no checked-in binary; exact revisions only in slice 1 (P5) |

**Cross-design**

| # | Question | Decision |
| --- | --- | --- |
| X-1 | `using` with several contexts | Yes, as slice X1 before D4.1; parameters remain the default way to pass tokens (P5, P6) |
| X-2 | One `Option(T)` in `core` | Yes, in D3 stage 1 (item 10) |
| X-3 | Diagnostic ranges in section 3 | Accept; SPEC.md records the registry with the first slice that uses a new range |