# Profiling

`crank profile` measures a Crank program or the compiler. Every mode prints
a table, or one JSON document with `--json` (each carries `schema` and
`version`). Exactly one mode is given per run. The program's own output is
discarded; standard input is passed to it.

## Allocations: `profile --alloc prog.crk [--backend interpreter|native|both] < input`

Schema `uni.profile.alloc` v1. Rows are the whole run (`totals`), each
allocation domain (`system` heap, `arena` blocks) and, in the interpreter,
each call site (file, line, enclosing function, allocating callee, domain).

| column | meaning |
| --- | --- |
| `allocations` | fresh allocations |
| `bytes_allocated` | bytes requested, growth targets included |
| `frees` | releases |
| `reallocs` | growths of a live allocation |
| `peak_live_bytes` | highest live bytes of that row |

**Interpreter (exact, backend independent).** `crank_lang/tooling/alloc_profile.py` observes
every `Buffer` and owned `Arena` the interpreter creates, resizes or releases
and reconciles them at each call and release. Bytes are payload bytes:
capacity times the native64 element stride; an owned arena counts its budget
in `system` and its blocks in `arena`. `consistent` is true when the tracked
live set equals the interpreter's own `live_allocations()` at exit. A growth
counts the old and the new block as live together, as the native copy does.
The step limit defaults to 50,000,000 (`--steps`).

**Native (per-domain totals).** The build adds `-DUNI_ALLOC_PROFILE`, which
compiles counters into `uni_allocate`, `uni_release` and
`uni_arena_allocate`; the program writes them at exit. The emitted C is the
same text with and without the flag and the hook is preprocessed away without
it, so ordinary builds pay nothing. Differences from the interpreter:

- no call sites, per-domain peak or `reallocs` (`null`); the runtime has no
  realloc, so native `allocations` = interpreter `allocations + reallocs`, and
  likewise for `frees`;
- bytes are block sizes, rounded up to 16 when the arena runtime is linked;
- a trap ends the process without writing the profile (reported as zeros);
- custom allocator providers and foreign allocations are not counted.

Clang Wasm and Direct Wasm have no allocation hook; use the interpreter.

## Function cost: `profile --functions prog.crk < input`

Schema `uni.profile.functions` v1, native release build only. Reports
user-space instructions, branches, branch misses and minor faults
(`crank_lang/tooling/native_instruction_profile.py`, perf_event_open; deterministic to a few
instructions), peak RSS (`crank_lang/tooling/benchmark_rss.py`, wait4) and, when `perf` is
installed, each function's share of instructions (sampled, so approximate).
Anything the machine cannot measure is listed under `unavailable`.

Per-function executed Wasm instructions (Direct and Clang Wasm, exact) are
measured by `tools/profiling/wasm_instruction_profile.py`, either for an exported function
taking a round count or, with `--main [--input FILE]`, for one whole run of
`main` with the given stdin (start-up included, like the native count). It
is not yet wired into `crank profile`.

## Compiler: `profile --compiler file.crk [--memory]`

Schema `uni.profile.compiler` v1. Compiles the file to a native program in a
scratch directory and aggregates `crank_lang/support/compiler_profile.py` phases: calls,
inclusive and exclusive wall time. `--memory` adds each phase's peak Python
heap from tracemalloc (children included); tracing slows the compile, so read
times from a run without it. Clang and the linker run as subprocesses: their
time is in the phase that waits for them, their memory is not counted.

## Compiler work per function

To find repeated checks and large generated functions, run this from the
checkout root with a new output path.

```sh
python3 tools/profiling/profile_compiler_work.py applications/kv/main.crk \
  --output outputs/kv-work.json --limit 10
```

The report counts visits to statements and expressions during checking,
visits during lowering, distinct nodes, concrete instantiations and emitted
C bytes. Compare visits to distinct nodes within each pass. A second visit
can be necessary when a generic function is instantiated with different
arguments. Use the timing profile above to check how much time those visits
cost.

By default the tool runs two instrumented compilations and checks that their
reports and C source agree. It compares the result with an uninstrumented
compilation as well. Use `--repeat 1` to skip the repeatability check while
retaining the comparison with ordinary emission.
