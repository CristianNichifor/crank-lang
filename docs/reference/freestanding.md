# Freestanding Wasm profile

The freestanding profile is a build-time boundary for heap-free, host-independent
WebAssembly kernels. It is not a native bare-metal target, an allocator capability,
a stack-usage proof or a real-time guarantee.

## Build contract

Use `--profile freestanding --target wasm`, with either the direct or Clang Wasm
backend, or `--target native` for a relocatable object (below). The default
profile remains `hosted`. The combined target rejects the freestanding profile
rather than silently producing a hosted executable.

The profile starts from the C exports, the main entry point and test entry
points in concrete typed IR. It includes their transitive callees, checking all
syntactic branches, deferred arguments and constructor fields. It excludes other
functions from emission. An unreachable helper may contain hosted operations;
a prohibited operation in a reachable function is rejected even in a branch
that happens not to execute. The entire input must still pass ordinary language
checking before this emission filter runs.

Default-heap or hosted-arena allocation and host I/O are prohibited. Fixed-region
allocation and rooted nested Buffer/ByteBuilder ownership are admitted when the
reachable call graph proves every allocation comes from a fixed local region.
Explicit borrowed Allocator helpers must resolve only to fixed providers. This includes capability-free diagnostic `print`. Pure lexical
contexts, fixed arrays, records, enums, borrowed views, checked arithmetic and
error unions remain available within the existing backend support boundary.
A fallible main returns status 1 on language failure without printing its error.
Traps remain traps. Export calling conventions remain unchanged.

The build checks the emitted Wasm structurally for zero imports and absence of
`memory.grow`. It writes a separate `module.profile.json` evidence file, leaving
`module.json` as the export manifest. The evidence includes the profile, roots,
reachable and excluded functions, and artifact checks. It is evidence for the
specific emitted artifact, not a general proof about arbitrary Wasm extensions.

## Native freestanding objects and `--no-trap` (kernel slice K0)

`--profile freestanding --target native` emits `module.c` and one object,
`module.o`, compiled with `-std=gnu11 -ffreestanding -fno-builtin -nostdlib`
and no `main`. The build checks the artifact and writes
`module.freestanding.json`:

- the preprocessor's dependency list names no header (E721 otherwise);
- `nm -u module.o` lists nothing outside `memcpy`, `memset`, `memmove` and
  `memcmp`, the routines a freestanding C compiler may call itself (E721
  otherwise). On macOS, the artifact check uses their Mach-O spellings
  (`_memcpy`, `_memset`, `_memmove` and `_memcmp`);
- `trap_instructions` counts `ud2`/`brk`/`udf` in `objdump -d`.

`--no-trap` (every backend) makes every operation whose emitted check could
trap a compile error, E720, reported at the operator, unless the compiler
proves it safe. In addition to operations emitted without a check, the
compiler accepts these cases.

- Checked `+`, `-` and `*` expressions built from integer literals and
  operands masked with nonnegative literals. Every intermediate result must
  fit the type. For example, for `x: u8`, `(x & 63) * 4 + 3` ranges from 3
  to 255. Adding 4 instead can overflow, so the compiler rejects that form.
- Fixed-array indexing when the index range lies entirely inside the
  declared length. For example, `TABLE[(x & 1) * 2 + 1]` selects element
  1 or 3 of a four-element table. This proof works for signed and unsigned
  indices. For a stable slice parameter, a dominating length guard can
  supply the same lower bound. After `if xs.len < 4 { return 0 }`, the
  compiler accepts `xs[(x & 1) * 2 + 1]`. This bound carries to `ys` when
  a guard also proves `ys.len >= xs.len`, including through a chain of
  stable slices. An unrelated guard or a length of only three elements
  leaves the lookup unproven.
- A right shift by a nonnegative literal below the width or by a count
  masked with such a literal, for example `x >> (n & 31)` for `i32`.
- A checked left shift when both operands are nonnegative literals or
  values masked by nonnegative literals, the largest count is below the
  width, and the largest result fits. For example, `(x & 15) << 4` fits a
  `u8`. For an `i8`, `(x & 7) << 4` fits, but `(x & 15) << 4` can overflow.
- Division or remainder by an integer literal other than zero or `-1`.
  For unsigned operands, `x / (d | 1)` is safe because the divisor has
  a set bit. For signed operands the compiler also requires the sign bit
  to be clear, as in `x % ((d & 127) | 1)` for `i8`. Both masks must be
  literals, with a positive OR mask and a nonnegative AND mask.
  These proofs also apply to `int.floor_div` and `int.floor_rem`. For signed
  values, `int.floor_rem(x, -1)` is always zero, even at the minimum value.
  The corresponding `int.floor_div(x, -1)` still requires an overflow check
  and is rejected with E720 when `x` is an unknown signed input.
- An `int.wrapping_shift_left`, `int.rotate_left` or `int.rotate_right` count
  given as a valid literal or masked with one. For example,
  `int.rotate_left(x, n & 15)` keeps the low four bits of the count for a
  16-bit value. The count expression still runs exactly once.

Masks prove only the outer operation. For example, the addition in
`x >> ((n + 1) & 31)` can still overflow. A shift left that may lose bits
is spelled `int.wrapping_shift_left`.

A no-trap native build fails if the object contains a trap instruction.
Direct Wasm applies the same rule (the C emitter decides what is proven, so
both backends accept the same programs) and writes `module.no-trap.json`
with its remaining `unreachable` and integer division instruction counts;
the `unreachable` directly after a `return` is a stack-typing filler no path
executes and is counted apart. `examples/freestanding-mix-checksum.crk` and
`examples/freestanding-kernel.crk` both build this way.

The arena runtime's own checks (a token no live arena issued, a reset or
destroy with live allocations, a double release) are cases the checker
already proves unreachable. A no-trap object defines `UNI_NO_TRAP`, and
there a failed check refuses the operation instead of trapping: the lookup
finds no slot, an allocation fails through its ordinary `try`, and a reset,
destroy or release leaves memory as it was rather than reusing it. So an
embedder region from `arena_from_address` builds in the kernel target
(`examples/kernel-allocator-hook.crk`, `examples/kernel-arena-reuse.crk`).
On the interpreter, hosted native builds and both hosted Wasm backends,
`arena_from_address` evaluates the address and size in order and returns
`mem.ArenaError.OutOfMemory`. A guest offset cannot grant access to native
storage. The [hosted refusal test](../../tests/fixtures/hosted-arena-address.crk)
checks both the operand effects and the error code.

`base:atomic` lowers to the compiler's `__atomic_*` builtins, which need no
header, so a native freestanding object passes E721 with atomic cells; the
kernel target still rejects `base:atomic` (E767).

Native allocator providers (`extern "C" allocator`, `NativeAllocator`) never
reach a freestanding object, so their runtime keeps its traps rather than
gaining `UNI_NO_TRAP` refusals: `runtime/c/c_provider_runtime.h` includes
`<stdlib.h>` and aborts on a broken provider contract, a hosted operation.
The freestanding profile already filters them (E212); the kernel target
reports E721 at the declaration or the first `NativeAllocator` use, before
the `--foreign-object` opt-in is consulted, and `runtime/c/c_provider_domains.h` stops
with an `#error` under `UNI_FREESTANDING` should any emission path bypass
that check. A kernel module takes memory from the embedder with
`arena_from_address` instead (`tests/test_kernel_k4.py`).

`python3 tools/checks/kernel_k0_checks.py ubsan` compiles the emitted C of every positive
differential-corpus fixture with GCC `-fsanitize=undefined
-fno-sanitize-recover=undefined`, runs it and requires the Clang executable's
exit status and stdout. `python3 tools/checks/kernel_k0_checks.py reproducible` builds
the same fixtures from two checkout paths and requires byte-identical C.

## What the boundary does not promise

Fixed-size values may still need linear memory, static data, a shadow stack and
compiler-generated numeric helpers. An import-free module need not be memory-free.
The host must provide execution fuel or interruption if untrusted code can loop.
Recursive execution can exhaust the stack. No total-memory or maximum stack bound
is inferred, and the host may independently control an exported Wasm memory.

Compiler time, module bytes, engine compilation time and guest execution time are
separate measurements. A small source file is not a binary-size guarantee. The
kernel and benchmark in `benchmarks/freestanding` supply reproducible evidence for
one workload; they do not establish MCU support or broad language performance.

## Fixed-region resource boundary

The fixed-region slice borrows a direct local byte array, accounting for headers,
alignment, simultaneous owners and retired growth slabs. Allocation exhaustion
is an ordinary error with no fallback heap. Both backends emit fixed memory
minimum=maximum for region-only modules. Nested List, Text, Map, Set and ByteBuilder
are admitted only through the checked fixed provider. See docs/reference/fixed-regions.md.

Lexically switchable allocators require a further lifetime and provenance design.
An owner returned from a scope must release through its original domain, and that
domain must outlive both the owner and its loans. Adding a hidden context pointer
alone does not establish either property. See [resource profiles](resource-profiles.md).

## CI verification

Compile with the profile in CI rather than trusting a previously copied sidecar:

```sh
./crank build examples/freestanding-kernel.crk --target wasm --profile freestanding --wasm-backend direct -o outputs/ci-kernel
python3 - outputs/ci-kernel <<'PY'
import hashlib
import json
from pathlib import Path
import sys
from resource_profile import verify_freestanding_wasm

output = Path(sys.argv[1])
binary = (output / "module.wasm").read_bytes()
evidence = json.loads((output / "module.profile.json").read_text())
assert evidence["format"] == "unified.resource-profile.v1"
assert evidence["profile"] == "freestanding"
assert evidence["wasm"]["sha256"] == hashlib.sha256(binary).hexdigest()
assert evidence["wasm"].get("hosted_allocator", evidence["wasm"]["allocator"]) is False
assert verify_freestanding_wasm(binary) == {"imports": 0, "memory_grow": 0}
PY
```

The hash binds evidence to the artifact and catches accidental drift; it does not
authenticate the producer. Allocator absence also relies on the trusted compiler's
reachable-type and effect checks. The structural scanner is scoped to the Wasm
instructions produced by these backends and is not a general-purpose validator.
The independent `test_freestanding_profile.py` suite checks both backends and is
included in `./crank verify`.
