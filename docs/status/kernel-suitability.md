# Kernel suitability: what Crank needs to be a foundation for a project like Linux

Status: research and gap analysis, 2026-12-10. Docs only; nothing here is
implemented. Branch `docs/kernel-suitability`.

Question: what would Crank's language design and architecture need so that
an operating-system kernel maintained the way Linux is could be written in
it, starting with one driver?

How to read the evidence:

- **fetched** means the page was fetched on 2026-12-10 and the statement
  was read from it. **search** means it comes from a search-engine summary
  of the page, not the page itself. **unverified** means it is from memory
  and must be checked before anyone relies on it.
- Crank's current state is cited as file:line on `origin/dev` at 3db5a65.
- Designs in flight are cited as `FILE.md:line` on their branch
  (`docs/memory-design`, `docs/unsafe-model-design`, `docs/interop-design`,
  `docs/concurrency-design`, `docs/cleanup-design`,
  `docs/typed-errors-design`, `docs/generics-design`, `docs/tooling-design`,
  `docs/language-gaps`). `docs/numerics-design` was not on origin when this
  was written, so numerics is cited only through docs/status/language-gaps.md.
- Severity is for the stated first target (section 4): **blocker** = no
  kernel driver can be written without it; **major** = a driver can be
  written but would not be accepted or would not scale past a demo;
  **minor** = needed later or has a workaround.

## 1. Summary

Crank is closer than a new language usually is on four points, and far on
three.

Close:

1. **Crank emits C.** The kernel is C compiled as "the GNU dialect of ISO
   C11" with gcc as "the usual compiler" and clang also supported
   (https://docs.kernel.org/process/programming-language.html, fetched).
   Rust needs LLVM: "Building a kernel with a complete LLVM toolchain is
   the best supported setup", GCC "is very experimental"
   (https://docs.kernel.org/rust/quick-start.html, fetched), and one
   maintainer said he would not look at Rust until GCC could compile it
   (https://lwn.net/Articles/952029/, fetched). A language whose output is
   C the kernel's own compiler accepts has no such problem, on any
   architecture, and can call kernel macros and static inline functions
   with no shim (section 3.11).
2. **Allocation is already explicit and fallible.** Allocators are explicit
   arguments, there is no implicit allocator context, and allocation
   failure "never traps and never aborts" (docs/design/memory-design.md:19, :22). That
   is the rule Linus Torvalds asked of Rust in 2021 (section 3.2).
3. **One failure rule.** Every fallible operation is `try` at the line where
   it can fail (docs/design/memory-design.md:22). The kernel's convention is the same
   shape: check every return, unwind with `goto` to one exit
   (https://docs.kernel.org/process/coding-style.html, fetched).
4. **No type-based aliasing, no undefined values, defined overflow**
   (docs/design/unsafe-model-design.md:25, :28; SPEC.md:409). The kernel builds with
   `-fno-strict-aliasing` and `-fno-strict-overflow` for the same reason
   (https://lwn.net/Articles/979747/, fetched, for the second flag;
   https://lwn.net/Articles/985721/, fetched, names both in
   `KBUILD_CFLAGS`).

Far:

1. **A trap aborts the program** (SPEC.md:117, :403; docs/status/language-gaps.md:307).
   A kernel cannot abort. Crank traps on overflow, bounds, division by
   zero and invalid casts (SPEC.md:409, :209, :569, :573).
2. **There is no native freestanding target.** The freestanding profile is
   Wasm only; native rejects it (docs/reference/freestanding.md:9-11). The native
   runtime includes `stdio.h`, `stdlib.h`, `string.h`, `math.h` and calls
   `malloc` (runtime/c/c_runtime.h:59-62, :158, :171).
3. **No shared-memory concurrency exists at all**: no atomics, no threads
   (docs/status/language-gaps.md:155), and the design in flight is structured tasks
   with atomics a stated non-goal (docs/design/unsafe-model-design.md:56-57). A kernel
   is interrupt handlers, per-CPU data, spinlocks and RCU.

Blockers, in dependency order: native freestanding build (3.1), no-trap
profile (3.3), header-authoritative C interop (3.9-3.11), Kbuild
integration and GCC (3.12), context tokens (3.6), the kernel memory model
(3.5). Everything else is major or minor for a first driver.

## 2. What kernel maintainers require

Each row is a requirement and where it is stated.

| # | Requirement | Source |
| --- | --- | --- |
| R1 | The language runtime is not available. Rust in the kernel "can link only core, but not std" | https://docs.kernel.org/rust/general-information.html (fetched) |
| R2 | Allocation states its context. `GFP_KERNEL`: "the calling context must be allowed to sleep". From an interrupt handler use `GFP_NOWAIT`. `GFP_ATOMIC` dips into reserves. `kmalloc` is bounded by `KMALLOC_MAX_SIZE` | https://docs.kernel.org/core-api/memory-allocation.html (fetched) |
| R3 | No hidden panic on allocation failure. Torvalds on the 2021 Rust RFC: hidden allocations that panic mean one of the main points of the work is broken | search summary of the "[PATCH 00/13] [RFC] Rust support" thread on lore.kernel.org; the thread returned HTTP 403 to the fetcher, so the wording is **unverified** |
| R4 | Do not kill the machine. "Use `WARN()` and `WARN_ON()` instead, and handle the 'impossible' error condition as gracefully as possible"; "using `BUG()` will destabilize a system or entirely break it" | https://docs.kernel.org/process/deprecated.html (fetched) |
| R5 | Size arithmetic for allocations is not open-coded: "Dynamic size calculations (especially multiplication) should not be performed in memory allocator" arguments | same (fetched) |
| R6 | No variable-length stack arrays | same (fetched) |
| R7 | Thread stacks are small and fixed: "THREAD_SIZE (4*PAGE_SIZE)" on x86-64, with separate one-page exception stacks | https://docs.kernel.org/arch/x86/kernel-stacks.html (fetched) |
| R8 | The memory model is the kernel's, not C11's. Unmarked concurrent accesses are unsafe: "It _must_not_ be assumed that the compiler will do what you want"; the compiler may combine, reload, invent or omit accesses and tear wide ones | https://www.kernel.org/doc/Documentation/memory-barriers.txt (fetched) |
| R9 | Access marking: plain accesses only where no concurrent access is expected; `READ_ONCE()`/`WRITE_ONCE()` restrict the compiler; `data_race()` only informs KCSAN | https://docs.kernel.org/dev-tools/lkmm/docs/access-marking.html (fetched) |
| R10 | Atomic ordering: non-RMW ops unordered, RMW ops with a return value "fully ordered", `_relaxed`/`_acquire`/`_release` override | https://docs.kernel.org/core-api/wrappers/atomic_t.html (fetched) |
| R11 | Locks have context rules. "Sleeping locks can only be acquired in preemptible task context." "Sleeping lock types cannot nest inside CPU local and spinning lock types." On PREEMPT_RT `spinlock_t` becomes a sleeping lock; `raw_spinlock_t` stays spinning | https://docs.kernel.org/locking/locktypes.html (fetched) |
| R12 | RCU readers do not block: "It is illegal to block while in an RCU read-side critical section" | https://docs.kernel.org/RCU/whatisRCU.html (fetched) |
| R13 | Per-CPU access is one instruction so preemption cannot split it; on x86 "the relocation to the per cpu base is encoded in the instruction via a segment register prefix" | https://docs.kernel.org/core-api/this_cpu_ops.html (fetched) |
| R14 | Compilers: GNU C 8.1 minimum; Clang/LLVM 17.0.1 optional; Rust 1.85.0 and bindgen 0.71.1 optional | https://docs.kernel.org/process/changes.html (fetched) |
| R15 | Clang builds cover arm, arm64, hexagon, loongarch, mips, powerpc, riscv, s390, sparc64, um, x86. Rust covers arm (ARMv7), arm64, loongarch, riscv (64-bit, LLVM only), s390, um, x86-64 | https://docs.kernel.org/kbuild/llvm.html, https://docs.kernel.org/rust/arch-support.html (both fetched) |
| R16 | No stable in-kernel API or ABI. Structure layout depends on compiler version and on configuration | https://docs.kernel.org/process/stable-api-nonsense.html (fetched) |
| R17 | Bindings follow the configured headers: Rust's "are generated at build time using the `bindgen` tool", which needs libclang | https://docs.kernel.org/rust/quick-start.html (fetched) |
| R18 | Drivers do not call C directly: "'Leaf' modules (e.g. drivers) should not use the C bindings directly"; safe abstractions sit between | https://docs.kernel.org/rust/general-information.html (fetched) |
| R19 | Every unsafe block is justified: `// SAFETY:` comments "must appear before every `unsafe` block" | https://docs.kernel.org/rust/coding-guidelines.html (fetched) |
| R20 | Names stay close to C: "a name as close as reasonably possible to the C side should be used" | same (fetched) |
| R21 | Conditional compilation follows Kconfig (`#[cfg(CONFIG_X)]`) | https://docs.kernel.org/rust/general-information.html (fetched) |
| R22 | Reproducible builds: no timestamps, user, host or absolute paths in the output; `-fdebug-prefix-map`, `-fmacro-prefix-map`, `SOURCE_DATE_EPOCH` | https://docs.kernel.org/kbuild/reproducible-builds.html (fetched) |
| R23 | Modules build with `make -C <kernel> M=$PWD` and `obj-m`; with `CONFIG_MODVERSIONS` the kernel refuses a module whose symbol CRCs differ | https://docs.kernel.org/kbuild/modules.html (fetched) |
| R24 | Error convention: action functions return 0 or a negative errno; predicates return a boolean | https://docs.kernel.org/process/coding-style.html (fetched) |
| R25 | Toolchain stability: the kernel uses unstable Rust features, "unstable features may change in the future", and the goal is stable only. Tracked in Rust-for-Linux issue 2; drivers may use only the features in `rust_allowed_features`. The minimum Rust version now follows Debian Stable | https://docs.kernel.org/process/programming-language.html, https://rust-for-linux.com/unstable-features, https://rust-for-linux.com/rust-version-policy, https://github.com/Rust-for-Linux/linux/issues/2 (all fetched; the issue page was truncated after `cfg(no_fp_fmt_parse)`, `arbitrary_self_types` and `asm_const_ptr`, so the full list is **unverified**) |
| R26 | Process: each subsystem decides; a maintainer may decline; a second language is acknowledged as extra work; breakage "should nevertheless be fixed as soon as possible, ideally before the breakage reaches Linus" | https://rust-for-linux.com/rust-kernel-policy (fetched) |
| R27 | Review burden is the recurring objection: "a second language", "wrappers with weird semantics", who handles tree-wide changes; abstractions wait for users and users for abstractions | https://lwn.net/Articles/952029/ (fetched) |
| R28 | Torvalds, 2024 Maintainers Summit: go ahead because nothing depends on it yet; maintainers need not know the language to accept it; production quality "will take years". Rust was declared no longer experimental in December 2025, about five years after the RFC | https://lwn.net/Articles/991062/, https://lwn.net/Articles/1049831/ (both fetched) |
| R29 | Unsigned wrap-around is intended behaviour in much kernel code: "unsigned arithmetic is well-defined as wrapping around, and it is so for a good reason" (Torvalds) | https://lwn.net/Articles/979747/ (fetched) |

## 3. Gap analysis

Each subsection: today, designs in flight, gap, severity, recommended
decision.

### 3.1 Freestanding, no-runtime builds and no hidden allocation

- **Today.** `--profile freestanding` is Wasm only; "Native and combined
  targets reject the freestanding profile" (docs/reference/freestanding.md:9-11).
  Native builds find `clang` on the path (crank_lang/backends/c/backend.py:1612, :1700), compile
  with `-std=c11` (crank_lang/backends/c/backend.py:1740), and the runtime header includes libc
  and calls `malloc` (runtime/c/c_runtime.h:59-62, :158, :171; runtime/c/c_arena_runtime.h:53).
  `buffer`, `buffer_fill`, `buffer_reserve` and `clone` allocate from an
  implicit process-lifetime allocator (SPEC.md:520-522).
- **In flight.** `base:` is the freestanding runtime with no OS
  (docs/design/memory-design.md:17); the system heap moves to `core:mem`
  (docs/design/memory-design.md:18); allocators become explicit arguments
  (docs/design/memory-design.md:19, :183-198). The Wasm freestanding check is by
  artifact: zero imports, no `memory.grow` (docs/reference/freestanding.md).
- **Gap.** No native freestanding target; no artifact check for native;
  the implicit allocator still exists until MEMORY-DESIGN D3 lands.
- **Severity.** Blocker.
- **Decision.** Add target profile `freestanding` for native with the same
  rule as Wasm: reachability from roots, and an artifact check. For native
  the check is: the object has no undefined symbol that the program did not
  declare `extern` (read with `nm -u`), and the emitted C includes no
  hosted header. A reachable hosted operation is **E721**. Only `base:` is
  importable; `core:` is not. No new allocation rule is needed: D3 already
  removes the implicit allocator.

### 3.2 Fallible allocation with a GFP-like context

- **Today.** Allocation failure is an ordinary error in fixed regions
  (docs/reference/freestanding.md, "Allocation exhaustion is an ordinary error").
- **In flight.** `allocator: mut Allocator` as the first value parameter,
  authority cannot be copied, returned or stored (docs/design/memory-design.md:190-198);
  every allocation is `try` (docs/design/memory-design.md:22).
- **Gap.** One `Allocator` authority has no notion of "may sleep". R2 needs
  the context to be part of the call, and R11 needs the compiler to refuse a
  sleeping allocation under a spinlock.
- **Severity.** Major (a driver can be written with a single non-sleeping
  allocator, but reviewers will ask for `GFP_KERNEL` where it is legal).
- **Decision.** No flag argument and no implicit state. The allocator
  authority is *derived from the context token* of section 3.6:
  `kmem.sleeping(mut task) -> kmem.Sleeping` and
  `kmem.atomic(atomic) -> kmem.Atomic`, both usable where a
  `mut Allocator` is expected. Because the sleeping authority borrows the
  task token, it cannot be used while that token is lent to a spinlock
  guard; the existing lend rule rejects it (E172,
  docs/design/concurrency-design.md:236). Lowering: the provider passes `GFP_KERNEL` or
  `GFP_ATOMIC`/`GFP_NOWAIT` as a constant; the token is zero-sized and
  erased. R5 is met by construction: `buffer(T, count)` computes the size
  with overflow as an error (SPEC.md:165).

### 3.3 Panics and traps: what replaces trap-on-overflow and trap-on-bounds

- **Today.** "A trap aborts the program" (SPEC.md:117); traps bypass
  cleanup and defers (SPEC.md:403-405). Addition, bounds, division by zero
  and float-to-integer casts trap (SPEC.md:409, :209, :569, :573). Only
  `wrapping_add` and `wrapping_mul` on `u64` do not (SPEC.md:122-124). Some
  checks are already proven away and emitted without a check
  (SPEC.md:436-487). The native trap is `__builtin_trap()`
  (runtime/c/c_runtime.h:99-102).
- **In flight.** Traps stay aborts; a freestanding build may name one
  `trap_handler` called before the abort (docs/status/language-gaps.md:307-321).
  Numerics is to add saturating and overflow-reporting forms
  (docs/status/language-gaps.md:144-146). Cleanup keeps "traps bypass all cleanup"
  because running `Drop` on a trap would need unwinding (docs/design/cleanup-design.md:348-352).
- **Gap.** R4. An abort in a driver is `BUG()`: with a lock held and
  cleanup skipped it takes the machine down. A handler called "before the
  abort" does not change that.
- **Severity.** Blocker.
- **Decision.** A build option `--no-trap` (implied by the kernel target),
  defined by one sentence: **in a no-trap build, an operation that could
  trap is a compile error unless the compiler proves it cannot (E720).**
  The author then writes what the kernel wants written anyway:

  | Operation | No-trap spelling | Failure |
  | --- | --- | --- |
  | `a + b` where overflow is a bug | `try math.checked_add(a, b)` | ordinary error at that line |
  | `a + b` where wrap is intended (R29) | `math.wrapping_add(a, b)` | none |
  | clamp | `math.saturating_add(a, b)` | none |
  | `xs[i]` | `try slices.at(xs, i)`, or an index the checker proves in range | ordinary error |
  | `a / b` | `try math.checked_div(a, b)`, or `b` proven non-zero | ordinary error |

  This is the owner's one failure rule applied to arithmetic and indexing:
  the failure is `try` at the line where it can happen. It costs nothing
  when unused (hosted builds keep operators that trap), and nothing extra
  when used: a checked add followed by a branch is what the trapping form
  already emits. Proven-safe sites (SPEC.md:436) keep the plain operator,
  so the proof work already done for speed is what keeps kernel code
  readable. The names come from the numerics design; this document only
  requires that they exist for every integer width.

  What remains after E720: stack overflow (3.8), and checks enabled by
  `--check-unsafe` (docs/design/unsafe-model-design.md:32). Those call the one
  `trap_handler`, which in the kernel binding is `BUG()`. Rust for Linux
  keeps panics for overflow and bounds (**unverified**); a no-trap profile
  would be stricter than Rust here, which is the property R3 and R4 ask
  for.

### 3.4 Undefined behaviour stance

- **Today.** Safe Crank has no undefined behaviour by rule: checked
  arithmetic, bounds, ownership (SPEC.md:132, :409). Emitted C is compiled
  with `-std=c11` and no `-fwrapv` or `-fno-strict-aliasing`
  (crank_lang/backends/c/backend.py:1740).
- **In flight.** U5: no type-based aliasing, memory is untyped bytes. U8:
  no undefined value. A violated unsafe precondition "is a trap where it is
  checked and undefined where it is not" (docs/design/unsafe-model-design.md:25, :28,
  :50-52).
- **Gap.** (a) The emitted C must stay defined under the kernel's flags
  *and* under plain C11, with both GCC and Clang; today only Clang is
  exercised. (b) Emitted C already declares scalar `mut` parameters `restrict`
  (SPEC.md:116-117) and the roadmap extends this to proven exclusivity
  (ROADMAP.md:47). That is sound inside Crank, but a kernel callback can
  hand the same object in twice through C, where no checker saw it; a
  wrong `restrict` is a silent miscompile.
- **Severity.** Major.
- **Decision.** State the contract: emitted C has no C undefined behaviour
  when the Crank source has none, without depending on any `-f` flag. Add a
  CI job that compiles the emitted C of the differential corpus with GCC at
  the kernel's minimum (R14) and runs it under UBSan. In the kernel target,
  `restrict` is not emitted on parameters of functions callable from C
  (`extern "C" fn` with a body); elsewhere it stays as today.

### 3.5 The kernel memory model against C11 atomics

- **Today.** Nothing: no atomics, no threads (docs/status/language-gaps.md:147, :155).
- **In flight.** Data races are "rejected at compile time by the existing
  ownership rules plus one new argument classification"
  (docs/design/concurrency-design.md:53-54). Atomics are a non-goal of the unsafe model
  and deferred by concurrency (docs/design/unsafe-model-design.md:56-57). Volatile "is
  not atomic and gives no cross-task ordering" (docs/design/unsafe-model-design.md:427).
- **Gap.** R8-R10, R12. The kernel defines its own model (LKMM,
  https://docs.kernel.org/dev-tools/lkmm/index.html, fetched: the documents
  under `tools/memory-model/`). Its primitives are macros with
  per-architecture implementations, and its ordering rules differ from
  C11's (for example value-returning RMW operations are fully ordered,
  R10). If Crank defined its own atomics on C11 `_Atomic`, kernel code
  would have two models.
- **Severity.** Blocker for anything shared between contexts; a driver with
  one lock and no lockless path can defer it.
- **Decision.** Two rules.
  1. **Crank adopts the host's model; it does not define one for the
     kernel.** In the kernel target there is no `base:atomic`. Marked
     accesses, barriers, atomics and RCU are `vendor:linux` functions whose
     bodies are the kernel's own macros, emitted as C at the call site
     (3.11). `linux.read_once(p)` is `READ_ONCE(*p)` in the emitted C, so
     its meaning is whatever that kernel version and architecture define,
     and KCSAN, lockdep and sparse see ordinary kernel code.
  2. **Safe Crank has no plain racy access.** R9 allows plain accesses only
     where nothing concurrent exists; Crank's exclusivity rule
     (docs/design/unsafe-model-design.md:26) is that property, checked. Shared mutable
     state is reachable only through a lock guard, an RCU read guard, an
     atomic cell or a per-CPU guard. The compiler must not introduce a
     second read of a value obtained from a marked access; today's rule
     that simple operands may be reread (commit 84ee691 on `perf/phase7`, "reread simple
     operands of inline checked arithmetic") needs an explicit exclusion
     for results of marked reads.

  For hosted programs, C11-style atomics in `core:` remain the
  concurrency design's business. The two do not mix: a module imports one
  or the other.

### 3.6 Per-CPU data, preemption and interrupt context, spinning and sleeping locks

- **Today.** Nothing. Capabilities exist as an idea: `IO` is an empty
  marker (SPEC.md:517), contexts pass a hidden pointer (SPEC.md:514).
- **In flight.** A task receives every capability "through its parameter
  list. Nothing is inherited, ambient or thread-local"
  (docs/design/concurrency-design.md:48-49). A `mut` argument lent to a task locks its
  root (docs/design/concurrency-design.md:236). Capability values are move-only and
  cannot be stored in buffers (docs/design/unsafe-model-design.md:413-415).
- **Gap.** R11-R13: nothing tracks "may sleep here". Rust for Linux checks
  this at run time and with an external lint (**unverified**).
- **Severity.** Major for the first driver, blocker for acceptance as
  "safer than C": sleeping in atomic context is one of the bug classes a
  new language is expected to remove.
- **Decision.** Context is a capability argument, not an effect system and
  not an attribute.

  | Token | Meaning | How a function gets it |
  | --- | --- | --- |
  | `linux.Task` | preemptible task context; may sleep | parameter of entry points the kernel calls in task context (probe, file operations) |
  | `linux.Atomic` | may not sleep | parameter of interrupt handlers; or from a guard |
  | `linux.Cpu` | preemption is off; per-CPU data is stable | from `linux.preempt_off(mut task)` or any atomic context |

  Rules, all using existing machinery:
  - Sleeping operations take `task: mut linux.Task`: mutex lock,
    `kmem.sleeping`, copy to or from user space, `synchronize_rcu`.
  - `spin.lock(lock, mut task) -> spin.Guard` lends the task token to the
    guard. While the guard lives the token is locked, so every sleeping
    call in that region is the existing lend error. The guard yields a
    `linux.Atomic` view for calls that need one. R11's nesting rule
    (sleeping inside spinning is illegal) is therefore a borrow error, with
    no new analysis.
  - `rcu.read_lock(...)` lends the same way (R12).
  - Per-CPU access takes a `linux.Cpu` view and lowers to the kernel's
    `this_cpu_*` macros (R13), so the single-instruction form is kept.
  - Tokens are zero-sized, erased in emitted C, and follow capability
    rules: not stored, not returned, not captured.
  - PREEMPT_RT (R11) changes which C lock a wrapper maps to, not the
    rules: `spin.Guard` still forbids sleeping calls, which is correct on
    both configurations; `raw_spin` is a separate wrapper.

  Lock *ordering* is not tracked; lockdep stays the tool for that.
  Honest limit: a C callback that calls back into Crank must be declared
  with the context it runs in; a wrong declaration in `vendor:linux` is a
  bug in the wrapper, which is where R18 puts that responsibility.

### 3.7 Inline assembly, naked functions, sections, symbol export, calling conventions

- **Today.** None. Exports are scalar-only with one convention
  (SPEC.md:591-594).
- **In flight.** Inline assembly is a non-goal (docs/design/unsafe-model-design.md:56).
  `extern "C" fn` with a body gives the C calling convention; `CFn` is a
  separate type (docs/design/generics-design.md:308-313). Conditional compilation is by
  file variant (docs/status/language-gaps.md:334-339).
- **Gap.** A driver needs: C-convention callbacks (covered), a named
  section and exported symbols for `module_init`, `MODULE_LICENSE` and
  friends, and Kconfig-conditional code (R21). Core and arch code needs
  assembly, naked entry points, `noinstr`-style sections and other
  conventions.
- **Severity.** Minor for a driver (module boilerplate can be one emitted
  macro block); blocker for arch code, which is out of scope until phase
  K5.
- **Decision.**
  - Module metadata is declared once in the entry module and emitted as the
    kernel's own macros (3.11). No general section attribute is needed for
    that.
  - A general `link_section("name")` and `export_symbol` attribute on
    `extern "C" fn` and on constants, lowered to the C attribute. Malformed
    or unsupported use is **E728**.
  - Assembly stays out of the language until K5. Until then arch-specific
    code is a `.S` or `.c` file in the same Kbuild directory, called
    through `extern "C"`. If it is added later, it is allowed only in
    `base:` and `vendor:` arch file variants inside `unsafe` (**E729**
    elsewhere), and is passed through to the C compiler's `asm` statement
    with declared inputs, outputs and clobbers.
  - Kconfig: `name.linux.crk` variants do not scale to thousands of
    `CONFIG_` symbols. Recommendation: configuration is a set of
    compile-time constants imported from a generated module
    (`vendor:linux/config`), used in ordinary `if`; both branches are
    always type-checked (keeping SPEC.md:71-72), and the untaken branch is
    not emitted. Declarations that exist only under a configuration are the
    one case that still needs file variants.

### 3.8 Stack limits and recursion

- **Today.** Recursion is allowed. The array limit of 1,048,576 elements
  per dimension is "not a total layout or stack-space guarantee"
  (SPEC.md:83-84). Direct Wasm frames are statically sized
  (SPEC.md:695-697). Native keeps the stack protector on (ROADMAP.md:33).
- **In flight.** Stack overflow becomes a defined trap R011 with
  `--stack-limit` (docs/status/language-gaps.md:313-318). "No total-memory or maximum
  stack bound is inferred" (docs/reference/freestanding.md).
- **Gap.** R7: 16 KiB, no guard page guarantee on every architecture
  (**unverified**), and a trap is not acceptable (3.3). A run-time limit
  is the wrong tool; the kernel needs a bound known at build time.
- **Severity.** Major.
- **Decision.** In a no-trap build `--stack-limit` is a *static* bound:
  - Frames are fixed-size (no variable-length arrays exist in Crank, which
    meets R6), so worst-case depth is a walk of the call graph.
  - A call cycle needs a declared bound on its depth or it is **E722**.
  - A chain whose sum exceeds the limit is **E723**, printing the chain.
  - `extern "C"` callees and indirect calls carry a declared budget; the
    default for an undeclared C callee is a documented constant.
  - Native frame sizes come from the C compiler (`-fstack-usage` in GCC
    and Clang, **unverified** for Clang's file format), so the analysis
    runs after C compilation and is reported in the build evidence file.
  This is stronger than what C or Rust code in the kernel gets today,
  which is a per-function frame warning and run-time detection
  (**unverified**).

### 3.9 Intrusive lists and pinned data

- **Today.** Owners move freely; views cannot be stored in records
  (docs/status/language-gaps.md:68). No address-of for locals
  (docs/design/unsafe-model-design.md:23).
- **In flight.** `Ptr(T)`/`MutPtr(T)` own nothing and have no origin
  (docs/design/unsafe-model-design.md:22). Arenas cannot be returned or contained
  (docs/status/language-gaps.md:95). `MustConsume` types reject implicit drop
  (docs/design/cleanup-design.md:25).
- **Gap.** `list_head`, wait queues, timers, work items and locks are
  embedded in a structure and hold its address. Moving the structure
  corrupts them. Rust needed `Pin` and an in-place initialisation library
  for this (**unverified** detail).
- **Severity.** Blocker for almost every real driver (a mutex is pinned).
- **Decision.** One type property, `pinned`, declared on a record:
  - A pinned value is created in place in storage that will not move:
    `try kmem.create(allocator, T, init_fn)` or a static. There is no
    by-value constructor result to move from.
  - It is never moved or copied: no by-value pass, no return, no buffer
    element. A violation is **E727**. A record containing a pinned field
    is pinned.
  - Fields are reached through `mut` borrows as today.
  - Destruction is `Drop` or `MustConsume` in place.
  This is simpler than Rust's `Pin` because Crank has no generic "move out
  of a mutable reference" to defend against; the rule is on the type, not
  on a pointer wrapper. Intrusive containers themselves live in
  `vendor:linux` over the kernel's list macros; `container_of` is an
  emitted C expression (3.11).

### 3.10 C ABI, layout, bitfields, packed, aligned, unions

- **Today.** C imports take six scalar types and `[]u8` (SPEC.md:727-730).
  Crank's own layouts are asserted in generated C but are "not a stable
  external" ABI (SPEC.md:326-327, :560-563). Native requires 8-byte
  pointers (SPEC.md:562); `usize` is 64 bits (SPEC.md:599).
- **In flight.** `extern "C" type` with declaration-order fields and
  `_Static_assert` on size, alignment and every offset
  (docs/design/interop-design.md:110-118). "Unions and bitfields stay excluded" (D5-3,
  docs/design/interop-design.md:118, :646).
- **Gap.** R16: kernel structure layout depends on configuration, compiler
  and options such as structure randomisation (R22 names the randstruct
  seed). Crank cannot own those layouts, and unions and bitfields are
  everywhere in kernel headers. A 32-bit kernel target is excluded by the
  64-bit `usize` rule.
- **Severity.** Blocker.
- **Decision.** A second kind of C record: **header-authoritative**.
  `extern "C" type Name from "linux/device.h" { field: T, ... }` declares
  only the fields the Crank code uses. Crank does not compute its size or
  offsets. Field access is emitted as the C expression `p->field`; size is
  emitted as `sizeof(struct name)`. The C compiler, with the kernel's real
  configuration, is the authority, and a `_Static_assert` on each declared
  field's type is emitted so a mismatch is a build error mapped back to
  the Crank declaration (**E725**). Consequences:
  - Bitfield and union members work because access is a C expression.
  - Such a type has no Crank-known size: it cannot be a by-value local,
    array element or generic data argument unless created through an
    allocator that takes its size from C. Misuse is **E724**.
  - Packed and aligned attributes need no Crank syntax for imported types.
    For Crank-defined wire formats, `packed` and `align(n)` on
    `extern "C" type` remain to be designed in interop (minor).
  - 32-bit targets stay out of scope (docs/status/language-gaps.md:332-333); this
    excludes arm (ARMv7) from R15. Owner question Q6.

### 3.11 Bindings with C headers and macros at scale

- **Today.** Hand-written scalar `extern "C" fn` declarations
  (SPEC.md:25, :717-756).
- **In flight.** `crank bindgen` runs Clang's AST dump "offline and by
  hand, never during a build", commits the output, and skips "variadic,
  union, bitfield, `long double`, function-like macro, inline function"
  (docs/design/interop-design.md:256-269). Cross-language inlining needs pinned LLVM
  bitcode (docs/design/interop-design.md:279-300).
- **Gap.** The kernel API is largely macros and static inline functions,
  and it changes every release (R16). Committed offline bindings go stale
  per configuration. Rust regenerates with bindgen and libclang on every
  build (R17) and wraps macros and inlines in C helper functions
  (**unverified**), which costs a call unless LTO is on.
- **Severity.** Blocker, and the place where emitting C is a structural
  advantage.
- **Decision.** **Header-inline declarations.**
  `extern "C" from "linux/spinlock.h" fn spin_lock(lock: MutPtr(spinlock_t))`
  means: the emitted C file includes that header and the call is emitted
  as the C call expression `spin_lock(lock)`, whatever `spin_lock` is: a
  function, a static inline or a function-like macro. No prototype is
  re-declared by Crank; the kernel header declares it. Type agreement is
  checked by the C compiler at every build, in the real configuration.
  - Zero overhead without LTO or bitcode: the kernel's inline and macro
    bodies are inlined by the kernel's compiler as they are for C code.
  - No libclang and no generator at build time. The offline generator
    stays useful to draft declarations.
  - Statement-like and control-flow macros (`list_for_each_entry`,
    `wait_event`) are not expressions and are not bindable this way. Each
    needs a hand-written Crank equivalent in `vendor:linux` over the
    underlying functions; this is the same wrapper work R18 requires.
  - Review rule from R19 adopted as is: every `unsafe` block in
    `vendor:linux` carries a justification comment, checked by the
    formatter or a lint (docs/design/tooling-design.md:30).
  - R20 adopted: wrapper names are the C names without the repeated
    prefix, qualified by module: `spin.lock`, `kmem.alloc`.
  - `vendor:` content pinning (docs/design/interop-design.md:419-470) cannot pin the
    kernel headers of whatever tree the module is built against. For the
    kernel target the pin is on the wrapper sources only, and the header
    check is the build itself.

### 3.12 Kbuild, GCC and Clang, reproducible builds

- **Today.** The compiler is Python and drives `clang` itself
  (crank_lang/backends/c/backend.py:1612, :1740). `-g` is always on and no prefix map is passed
  (docs/design/tooling-design.md:265).
- **In flight.** Deterministic emitted C is to be measured; binaries are
  "expected to fail today across checkout paths"
  (docs/design/tooling-design.md:263-265). `crank build --reproduce-check`
  (docs/design/tooling-design.md:270-272). Every build is offline
  (docs/design/tooling-design.md:26).
- **Gap.** Kbuild must drive the C compiler with its own flags, not Crank.
  GCC is "the usual compiler" (R14) and the only one for architectures
  outside the Clang list in R15. Crank's emitted C has never been compiled
  with GCC, and the runtime header uses Clang-only attributes for Wasm
  imports (runtime/c/c_runtime.h:38-42, in the Wasm branch).
- **Is GCC needed?** Yes. Not for a demo on x86-64 or arm64, where
  `LLVM=1` works, but for acceptance: distributions build with GCC and R15
  lists architectures Clang does not cover. It is also the cheapest
  advantage Crank can claim over Rust, so it should be claimed early.
- **Severity.** Blocker (Kbuild), major (GCC).
- **Decision.**
  - New command `crank emit-c --target linux-kernel -o dir/`: writes C and
    stops. No compiler is invoked, no runtime is linked.
  - A Kbuild rule turns `.crk` into `.c`, then Kbuild compiles it like any
    other file. Flags, sanitizers, prefix maps and module signing are then
    Kbuild's, which gives R22 and R23 without Crank doing anything except
    emitting no timestamps or absolute paths in the C (including in
    `#line` directives: emit paths relative to the source root).
  - Emitted C for this target is restricted to GNU C11 accepted by GCC 8.1
    and Clang 17.0.1 (R14) and is compiled with `-Werror` in CI on both.
  - The Python compiler as a kernel build dependency is acceptable for an
    out-of-tree module, not for in-tree code (**estimate** of maintainers'
    reaction; the kernel build already runs some Python scripts,
    **unverified**). The path to in-tree is the self-hosted compiler
    (ROADMAP.md phase 6), bootstrapped from emitted C.

### 3.13 Code size and compile time at Linux scale

- **Today.** A build takes about 0.6 s, mostly in clang (ROADMAP.md:25).
  One C file is emitted per program (crank_lang/backends/c/backend.py:1740 compiles a single
  `cfile`). Generics always specialise, with budgets of 256
  (docs/design/generics-design.md:260-267).
- **In flight.** Instance names become content hashes
  (docs/design/generics-design.md:297-300); `--generic-report` gives bytes per instance
  (docs/design/generics-design.md:279-284); merging identical bodies on native is left
  to the toolchain (docs/design/generics-design.md:289).
- **Gap.** A kernel is tens of thousands of translation units built in
  parallel and incrementally (**estimate**, not measured). Whole-program
  emission into one C file does not scale to that, and there is no
  stable Crank-to-Crank calling convention across separately compiled
  units. Stack protector and per-call checks add size; the kernel has
  size-sensitive configurations.
- **Severity.** Minor for one driver (it is one unit), blocker for
  anything larger.
- **Decision.** One emitted C file per Crank module, with a generated
  header for its exports, so Kbuild parallelism and incremental rebuilds
  apply. Generic instances are emitted in the unit that requests them with
  hashed names and weak or `static` linkage (owner question Q5). Exit
  measure in K3: object size of the Crank driver within 10% of the C
  driver it reimplements, measured with `size` (target, not a result).

### 3.14 Module loading

- **Today / in flight.** Nothing specific.
- **Gap.** None in the language once 3.7, 3.11 and 3.12 hold: a loadable
  module is an ELF object Kbuild links, with metadata sections produced by
  the kernel's macros, and `CONFIG_MODVERSIONS` CRCs computed by the
  kernel's tools over C symbols (R23). Because Crank's output is C, those
  tools see nothing unusual; how they treat generated C is **unverified**
  and is a K2 exit check.
- **Severity.** Minor.
- **Decision.** No language feature. The entry module declares
  `linux.module(name, license, init, exit)`; the emitter writes the macro
  block.

### 3.15 Error handling: errno and ERR_PTR as typed errors

- **Today.** `!T` carries a UTF-8 string error (SPEC.md:504).
- **In flight.** Error enums are a `u32` code, 0 is success, "variants are
  numbered from 1 in declaration order"; `E!T` is `{ code, value }` and
  returns in two registers on native (docs/design/typed-errors-design.md:226-239).
  "Errors still do not cross the C boundary" (E317,
  docs/design/typed-errors-design.md:263-264). Wrappers convert status codes by hand
  (docs/design/interop-design.md:210-222). A host table generates one enum from errno
  (docs/design/typed-errors-design.md:265-267).
- **Gap.** R24: every kernel entry point returns a negative errno or an
  error encoded in a pointer. Converting through a lookup at each boundary
  costs instructions on the failure path and, worse, invites a mapping
  bug. Strings as errors are unusable in a kernel.
- **Severity.** Major (typed errors themselves are a prerequisite; the
  errno mapping is small once they exist).
- **Decision.**
  - Allow explicit codes on error enum variants
    (`NoMemory = 12`). A duplicate or zero code is **E726**.
    `linux.Errno` is generated from the kernel's errno headers with the
    kernel's values.
  - At a C boundary, `linux.Errno!void` converts to `int` as one negate,
    and `linux.Errno!T` for a pointer `T` converts to the `ERR_PTR`
    encoding through the kernel's own `IS_ERR`/`PTR_ERR`/`ERR_PTR` inline
    functions (3.11). E317 gets this one exception, for enums marked as
    C status enums.
  - String errors (`!T` without an enum) are rejected in a no-trap
    freestanding build with the existing typed-error diagnostics, since
    there is no allocator-free way to carry them usefully.

### 3.16 MMIO, volatile and DMA

- **Today.** Nothing.
- **In flight.** `base:mmio`: a move-only `mmio.Region` created under
  `unsafe`, safe `read_uN`/`write_uN` with exactly one access of that
  width, bounds checked at compile time for constant offsets (E373),
  writes need `mut` so register write races are excluded; `E372` until a
  native freestanding target exists (docs/design/unsafe-model-design.md:393-433).
- **Gap.** (a) In Linux, device memory is reached through `ioremap` and
  accessor functions that vary by architecture, not through a volatile
  dereference (**unverified** in detail). (b) A non-constant offset is a
  bounds trap, which 3.3 forbids. (c) DMA: a buffer handed to a device
  must not be touched by the CPU until it is handed back, and addresses
  seen by the device differ from kernel addresses.
- **Severity.** Major.
- **Decision.**
  - Keep the `mmio.Region` API; in the kernel target its provider is
    `vendor:linux/io` and the accessors lower to the kernel's `readl` /
    `writel` family by 3.11. A region comes from `try io.remap(...)` and is
    `MustConsume` (unmap).
  - Under no-trap, a non-constant offset uses `try mmio.read_u32_at(...)`
    or a register block type whose offsets are constants.
  - DMA mapping is an ownership transfer the checker already understands:
    `try dma.map(device, mut buffer, direction) -> dma.Mapping` lends the
    buffer to the mapping, so CPU access while mapped is the existing lend
    error; `dma.unmap` consumes the mapping (`MustConsume`,
    docs/design/cleanup-design.md:25). This is a property C cannot check and Rust
    expresses the same way (**unverified**).

### 3.17 Toolchain stability and versioning

- **Today.** No numbered release; snapshots by commit; C ABI, artifacts and
  layouts explicitly unstable (docs/guides/versioning.md).
- **In flight.** No edition marker before 1.0; the manifest names the
  language version at 1.0 (docs/status/language-gaps.md:375-377). Diagnostic registry
  with a test (docs/status/language-gaps.md:368-369).
- **Gap.** R14, R25. Maintainers need: a minimum compiler version that
  distributions ship, a promise that a newer compiler builds older kernel
  sources (LTS kernels live for years), and no dependence on unstable
  features. Rust's five-year path was spent largely on this.
- **Severity.** Major for a driver experiment, blocker for in-tree.
- **Decision.**
  - Nothing a kernel target uses may be experimental: the kernel profile
    accepts only language features marked stable in the conformance index
    (docs/status/language-gaps.md:372-374). There is no feature-flag escape for kernel
    code; that is the lesson of R25.
  - Emitted C for a given source and compiler version is byte-identical
    (docs/design/tooling-design.md:265) and may be shipped. A kernel tree could then
    build a Crank driver with only a C compiler, which removes the
    toolchain question for consumers. Whether maintainers accept shipped
    generated C is a process question (Q3).
  - From the first numbered release, state an LTS rule: compiler N builds
    every source accepted by N-k for a fixed k, tested by building pinned
    tags of the kernel-side wrappers in CI.

### 3.18 Process and people

- **Gap.** This is not a language feature and is the largest risk. R26-R28:
  adoption is per subsystem, a maintainer may say no, a second language is
  real review cost, and a *third* language is a harder case than Rust's
  was, with Rust now permanent (R28). Rust arrived with a memory-safety
  argument and major vendors behind it and still needed about five years.
- **Severity.** Blocker for upstream Linux; not a blocker for proving the
  design.
- **Decision.** Do not target upstream Linux as a goal. Target *being the
  kind of language a Linux-like project could adopt*, shown by an
  out-of-tree driver and by a small kernel of our own. Design choices that
  reduce review burden, each traceable to a requirement above:
  - emitted C is readable and stable, so a C maintainer can review the
    output when in doubt (R27);
  - no shim layer between Crank and kernel inline functions (3.11), so
    there are fewer "wrappers with weird semantics" (R27);
  - GCC works (R14, R15);
  - names follow C (R20); calls are qualified, so `grep` finds every use
    of a kernel API, which tree-wide refactoring depends on (R27).

## 4. Severity overview

| Area | Section | Severity for a first driver | Covered by a design in flight |
| --- | --- | --- | --- |
| Native freestanding, no hidden allocation | 3.1 | blocker | partly (memory design; Wasm freestanding) |
| GFP-like allocation context | 3.2 | major | partly (explicit allocators) |
| No-trap profile | 3.3 | blocker | no (trap handler only) |
| Undefined behaviour contract, GCC | 3.4 | major | partly (unsafe model) |
| Kernel memory model | 3.5 | blocker when state is shared | no |
| Context tokens, locks, per-CPU | 3.6 | major | no (machinery exists) |
| Assembly, sections, export | 3.7 | minor (driver), blocker (arch) | no |
| Static stack bound | 3.8 | major | partly (run-time limit) |
| Pinned data, intrusive lists | 3.9 | blocker | no |
| Header-authoritative layout, unions, bitfields | 3.10 | blocker | no (excluded by D5-3) |
| Header-inline bindings, macros | 3.11 | blocker | no (offline generator skips them) |
| Kbuild, GCC, reproducible | 3.12 | blocker | partly (tooling) |
| Per-module emission, code size | 3.13 | minor (driver), blocker (scale) | partly (generics G5) |
| Module loading | 3.14 | minor | no |
| errno typed errors | 3.15 | major | mostly (typed errors) |
| MMIO, DMA | 3.16 | major | mostly (unsafe model U10) |
| Versioning | 3.17 | major | partly |
| Process | 3.18 | blocker upstream | no |

## 5. Proposed diagnostics (E720-E739)

docs/status/language-gaps.md:533-534 takes E700-E719; this document takes E720-E739.
The registry is not edited here.

| Code | Rule |
| --- | --- |
| E720 | operation can trap in a no-trap build and is not proven safe (names the operation and the non-trapping spellings) |
| E721 | hosted operation, libc symbol or `core:` import reachable in a native freestanding build |
| E722 | call cycle without a declared depth bound under a static `--stack-limit` |
| E723 | worst-case stack use exceeds `--stack-limit` (prints the call chain and frame sizes) |
| E724 | header-authoritative C type used where a Crank-known size is required (by-value local, array element, generic data argument) |
| E725 | header-inline or header-authoritative declaration disagrees with the C header (reported from the C compiler's assertion, mapped to the Crank line) |
| E726 | error enum explicit code is zero, duplicated or out of range |
| E727 | value of a `pinned` type moved, copied, returned or stored by value |
| E728 | malformed or unsupported `link_section` / `export_symbol` / module metadata declaration |
| E729 | assembly outside an `unsafe` block in a `base:` or `vendor:` architecture variant (reserved until K5) |
| E730-E739 | reserved |

Sleeping in atomic context needs no new code: it is the existing lend
error on the context token (3.6).

## 6. Phased path

Each phase has exits that a command can check. None changes hosted
programs: every exit includes "the count gate shows no change for the
existing benchmark programs", checked with
`python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD`.

| Phase | Scope | Needs | Measurable exit |
| --- | --- | --- | --- |
| K0. Native freestanding | 3.1; `crank emit-c`; emitted C accepted by GCC and Clang | memory design D1-D3 merged | (a) `nm -u` on the object of a freestanding program lists only declared externs; (b) the differential corpus's emitted C compiles with `-std=gnu11 -Werror` under GCC 8.1 and Clang 17.0.1 and passes under UBSan; (c) emitting twice in two checkout paths gives byte-identical C |
| K1. No-trap | 3.3, 3.15 explicit codes | numerics checked/wrapping/saturating forms; typed errors T1-T2 | (a) a no-trap build of the freestanding benchmark kernel has zero `__builtin_trap` call sites outside `trap_handler` (grep of emitted C, then `objdump`); (b) E720 rejection tests on all four backends; (c) instruction count of the no-trap build within 1% of the trapping build on the same program |
| K2. Hello module | 3.10, 3.11, 3.12, 3.14 | interop slices for pointers and callbacks | an out-of-tree module written in Crank builds with `make -C <kernel> M=$PWD` under both GCC and `LLVM=1`, against one LTS and one current kernel, loads and unloads in QEMU with no warning in `dmesg`, with `CONFIG_MODVERSIONS` on |
| K3. First real driver | 3.2, 3.6, 3.9, 3.16 | K1, K2 | a driver that has a C reference in the tree (a null block device or a simple platform character device; choice is Q2) passes the same functional test as the C one; runs clean under lockdep, KASAN and KCSAN; object size within 10% (`size`) and executed instructions within 5% (`perf stat -e instructions`) of the C driver on a fixed workload. A seeded "sleep under spinlock" and a seeded "use while DMA-mapped" bug are each rejected at compile time |
| K4. Shared state | 3.5, 3.8, 3.13 | K3 | RCU-protected list and per-CPU counter wrappers with litmus-style tests; static stack bound reported for the K3 driver and under 8 KiB; per-module emission with an incremental rebuild touching one module recompiling one C file |
| K5. Beyond drivers | 3.7 assembly; own small kernel; self-hosted compiler | K4, roadmap phase 6 | a minimal Crank kernel boots in QEMU on x86-64 and arm64 to a serial prompt with interrupts on; an RFC is only considered after this |

The first target is therefore exactly: **a freestanding kernel module
written in Crank against the kernel's C headers, built by Kbuild with GCC
and with Clang** (K2), then a real driver measured against its C twin (K3).

Order against the existing roadmap (ROADMAP.md "Phases ahead"): K0 fits
inside phase 2 (resource profiles); K1 needs numerics and typed errors; K2
is a consumer of phase 5 interop and should shape it now, because 3.10 and
3.11 contradict two accepted interop decisions (D5-3 excluding unions and
bitfields; offline-only binding generation). They do not replace those
decisions for hosted `vendor:` packages; they add a second mode.

## 7. Owner questions, each with a recommendation

| # | Question | Recommendation |
| --- | --- | --- |
| Q1 | Is kernel suitability a goal that may constrain other designs now, or a later check? | Constrain now, cheaply: adopt the no-trap rule (3.3) and header-inline declarations (3.11) as requirements on the numerics and interop designs. Both are additive, cost nothing when unused, and are far more expensive to retrofit. Defer everything else to its phase |
| Q2 | Which first driver? | A null block device or a simple character device with a C reference in the tree, so K3 has a C twin to measure against. Not a GPU or network driver: they depend on the largest wrapper surfaces |
| Q3 | Ship emitted C, or require the Crank compiler at kernel build time? | Support both, default to compiler at build time. Shipped C is the fallback that removes the toolchain objection (3.17); whether a kernel project accepts generated C in tree is theirs to decide |
| Q4 | No-trap: an attribute per function, or a whole-build option? | Whole-build option implied by the kernel target. A per-function attribute creates two dialects inside one module and makes "can this trap" depend on the reader finding the attribute, which fails the clear-names rule |
| Q5 | Generic instances across separately compiled modules: weak symbols with hashed names, or `static` per unit? | Hashed names with weak linkage, falling back to `static` where a target lacks it. It keeps code size flat as units multiply, and G5.7 already makes names order-independent |
| Q6 | 32-bit kernel targets (`usize` is fixed at 64 bits, SPEC.md:599)? | Stay 64-bit only through K4. Record it as a known exclusion (arm ARMv7 in R15). Revisit with LANGUAGE-GAPS Q5 |
| Q7 | Context tokens as explicit parameters add an argument to most kernel functions. Accept the verbosity, or allow them through `using`? | Explicit parameters. It matches "allocators and capabilities are explicit arguments", the tokens are erased so the cost is only in source, and a reader sees at each signature whether a function may sleep, which is what reviewers ask about first |
| Q8 | Should `restrict` be emitted in kernel builds? | Keep it for Crank-to-Crank calls, where the checker proves exclusivity; drop it on functions C can call, where nothing proves it (3.4) |
| Q9 | Should Crank define its own atomics for hosted programs with C11 semantics while the kernel target uses LKMM primitives? | Yes, two separate modules that cannot be imported together; one model per program. Trying to unify them means either weakening LKMM code or over-constraining hosted code |
| Q10 | Is upstream Linux an aim? | No. The aim is the properties (sections 3 and 6), shown out of tree and in a small kernel of our own. An approach to a subsystem maintainer is considered only after K5 and a numbered, stable release |

## 8. What was not verified

- Linus Torvalds' 2021 statement on panicking allocations (R3): the lore
  thread refused the fetch; only a search summary was read.
- The full list of unstable Rust features in Rust-for-Linux issue 2 (R25):
  the page was truncated.
- All statements marked **unverified** in the text: Rust for Linux's
  overflow and bounds behaviour, its use of C helper functions for macros,
  `Pin` and in-place initialisation details, kernel frame-size warnings,
  `-fstack-usage` under Clang, the kernel build's use of Python, how
  `ioremap` accessors are implemented, and how modversions treats
  generated C.
- No measurement was made for this document. Every number in section 6 is
  a target, and every size or scale statement in 3.13 is an estimate.
- The emitted C was not compiled with GCC here. Which compiler builtins
  the emitted C uses was not audited; K0 exit (b) is that audit.
