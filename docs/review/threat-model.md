# Threat model

The attacker writes Crank source. The compiler, the runtime in `runtime/`, the
libraries in `base:` and `core:`, Clang and the Wasm engine are trusted to do
what their own documents say; a bug in the first three is a finding, a bug in
Clang or the engine is not.

## Promised

For a program the checker accepts, with no `unsafe` block of its own and no C
import, built with this repository's compiler:

- **Memory.** Every access goes to live storage of the accessed type. No use
  after release, no double release, no write to read-only bytes.
- **Bounds and arithmetic.** A checked operation that fails, such as an index
  outside its bounds or an integer overflow, stops the program with its trap
  code (SPEC.md, "Trap reports" and "Tests"). `--release` removes a check only where
  SPEC.md "Proven check elision" allows it.
- **Cleanup.** Every owner is destroyed exactly once on every path that is not a
  trap, in the order of SPEC.md "Evaluation and cleanup" and "Destruction order".
- **Tasks.** No data race: what tasks may share is fixed by SPEC.md "What tasks
  may share".
- **Agreement.** The interpreter, native, Clang Wasm and Direct Wasm give the
  same output and outcome.
- **The `unsafe` libraries.** The `unsafe` blocks inside `base:` and `core:`
  keep these promises for every safe caller.

## Not promised

- **`unsafe` in the program.** Inside `unsafe` the author is responsible for
  pointer validity, lifetime and aliasing. [rules.md](rules.md) has draft text
  for what that duty is; it is not in SPEC.md yet.
- **C imports.** A foreign function may do anything. `--foreign-header` checks
  the declarations, not the behaviour.
- **Stack depth beyond R011.** A program that recurses deeper than 1000 calls is
  not portable (SPEC.md, "Call depth"). Running out of stack ends with
  `error[R011]: Stack overflow` where the backend can tell; a program with C
  imports, a release native build and a worker thread still end with a plain
  fault. The stack sizes differ: 64 KiB on Direct Wasm, 1 MiB on Clang Wasm, the
  host's limit on native. A different depth at which the stack runs out is a
  finding only when a program inside 1000 calls and inside 64 KiB of frames ends
  differently.
- **After a trap.** A trap ends the program. Owners and `defer` do not run, so a
  resource held at a trap is not released.
- **Memory exhaustion of the host.** An allocation that fails gives
  `mem.Error.OutOfMemory`; the Linux out-of-memory killer is outside the model.
- **Leaks.** A program that never releases what it may keep is not unsound.
  A leak of an owner the language says is destroyed is a cleanup finding.
- **Timing and side channels**, and denial of service by a slow compile.
- **Other build systems.** C emitted with `--emit c` is compiled by someone
  else's flags; the review covers the builds `./crank build` makes.
- **Platforms without CI.** macOS and Windows are not tested.
