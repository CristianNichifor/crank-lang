# Freestanding Wasm profile

The freestanding profile is a build-time boundary for heap-free, host-independent
WebAssembly kernels. It is not a native bare-metal target, an allocator capability,
a stack-usage proof or a real-time guarantee.

## Build contract

Use `--profile freestanding --target wasm`, with either the direct or Clang Wasm
backend. The default profile remains `hosted`. Native and combined targets reject
the freestanding profile rather than silently producing a hosted executable.

The profile starts from public exports, the main entry point and test entry
points in concrete typed IR. It includes their transitive callees, checking all
syntactic branches, deferred arguments and constructor fields. It excludes other
functions from emission. An unreachable helper may contain hosted operations;
a prohibited operation in a reachable function is rejected even in a branch
that happens not to execute. The entire input must still pass ordinary language
checking before this emission filter runs.

Reachable allocation, buffer ownership, allocator-state inspection and host I/O
are prohibited. This includes capability-free diagnostic `print`. Pure lexical
contexts, fixed arrays, records, enums, borrowed views, checked arithmetic and
error unions remain available within the existing backend support boundary.
A fallible main returns status 1 on language failure without printing its error.
Traps remain traps. Export calling conventions remain unchanged.

The build checks the emitted Wasm structurally for zero imports and absence of
`memory.grow`. It writes a separate `module.profile.json` evidence file, leaving
`module.json` as the export manifest. The evidence includes the profile, roots,
reachable and excluded functions, and artifact checks. It is evidence for the
specific emitted artifact, not a general proof about arbitrary Wasm extensions.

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

## Next resource boundary

The next allocator slice should bind one fixed allocation domain per instance.
That can preserve implicit provenance while making its memory ceiling explicit.
It must account for allocator headers, alignment, fragmentation, simultaneous
owners and growth attempts. Allocation exhaustion remains an ordinary error;
there must be no fallback to another heap.

Lexically switchable allocators require a further lifetime and provenance design.
An owner returned from a scope must release through its original domain, and that
domain must outlive both the owner and its loans. Adding a hidden context pointer
alone does not establish either property. See [resource profiles](RESOURCE-PROFILES.md).
