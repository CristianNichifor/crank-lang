# Arena configuration parser

The combined hosted gate passed: 1,108 conformance checks, 112 sanitizer checks
and 580 direct-Wasm coverage entries over 147 fixtures, with zero unsupported
fixtures. No benchmark performance measurements have been run.

`core.config.parse(space: mut Allocator, input: []u8) -> map.Error!ParseResult` uses the
same byte grammar, diagnostics, spans, source-order entries and digest as the
unchanged linear and hashed parsers. Its `Entry`, `DiagnosticKind`, `Diagnostic`
and `ParseResult` are module-local nominal types with the same public shapes as
the hashed parser. The scanner is copied unchanged from `config_hashed`.
This parser was `core:config_arena` until 2026-12-25, when it became the only one in core.

The caller supplies a live arena. Parsed entries remain dependent on it; the
caller must consume/destroy them before reset or destruction. Ordinary language
errors clean up owners, while traps do not unwind.

## Allocation path

Whole-input UTF-8 validation comes first. Each line is completely scanned before
allocating its composite duplicate key, so syntax/escape diagnostics precede
allocation on that line. Duplicate detection uses the existing chained Map keyed by composite
`section + NUL + key` bytes. Before the line loop, one byte pass counts lines
that start with a name byte, space or tab, an upper bound on assignments, and
the index is created with half that many buckets (at least eight, at most
1048576), so it never rehashes while parsing. Section headers, comments and
blank lines are not counted; indented comments and invalid lines are, so the
reservation can exceed the final need. If that reservation fails, the parser
falls back to the eight-bucket index and its ordinary growth path, as a failed
rehash does; the failed attempt may already have consumed bump budget.

The entries List uses `with_capacity_in`; the index uses `Map.new_in` and
`Map.add_bytes_in`. Accepted entry section/key/value slabs and composite keys
use exact-capacity `arena_reserve` followed by byte pushes. No ByteBuilder or default
heap fallback is used by this parser. Map bucket growth retains its original
slab domain, while new bucket/key/scratch allocations explicitly receive the
same supplied arena.

The composite slab moves into the map as its stored key, so composite bytes are
written once; a duplicate or failed insert releases it, but its bump charge is
retained. Every successful carve, including a
zero-capacity descriptor, charges a 16-byte header plus payload rounded to 16
bytes. Growth stages a new slab and releases the previous one without restoring
bump space. A failed individual carve does not advance the bump. A failed map
rehash can already have made successful preparation carves; its logical contents
remain intact while budget may be consumed.

This changes memory and OOM behavior relative to both older parsers. A valid
large document can exhaust the arena even when its final live data would fit.
A composite allocation can fail before a duplicate is reported. Equal OOM
thresholds across native, Wasm, interpreter or reference ports are not promised.

## Report program

`examples/config-arena-report.crk` reads input using the existing default input
allocator, then creates a 64 MiB hosted arena. It parses and summarizes entries
into scalar counters/digest, destroys the parsed owners and arena, and checks
`live_allocations() == 0` before emitting the scalar report. Input allocation,
host I/O and parser arena backing are separate allocations.

On successful allocation, the report protocol is the same as the unchanged
hashed/linear examples. Allocation errors use `allocation failed` and produce
no partial report. The CLI's fixed budget is an explicit experiment setting,
not an automatic budget derived from input size.

## Benchmark preparation

`tools/bench/benchmark_config_arena.py` is a separate harness. It reuses the hashed harness's
independent oracle vectors, three collision probes, three workload byte strings,
seed, randomized execution order and output protocol. It targets Unified native,
direct Wasm, Clang Wasm and standalone C/Rust/Go/Zig ports.

All four standalone ports have passed the shared 223-case correctness corpus.
They use explicitly labeled custom bounded bump implementations, rather than
bumpalo or the Zig standard arena allocator. The harness deliberately refuses
to build while a port source is missing.
Correctness evidence and a frozen source snapshot must exist before measurement.
No timing should be inferred from this implementation document. See
`benchmarks/config-arena/README.md` for current preparation status and required
comparison limits.

Performance reports require a checked separate large-input peak RSS observation
for every variant. The collector uses Linux `wait4` for the exact target child
and reports KiB. It includes the whole native/Node process and Go GC, not live
parser heap; Wasm observations use a fresh process/instance and first call.
No benchmark timing samples have been collected. Separate correctness-only
collector/provider RSS controls do not establish benchmark memory comparisons.

The RSS collector is a small native C supervisor that starts before the target
and forks/executes it after the supervisor's own exec. This avoids inheriting a
large Python benchmark driver's resident-memory floor. The helper is compiled
and checked before benchmark builds/timed intervals; raw metadata records its
source/binary hashes and compiler command/version. Linux `ru_maxrss == 0` is
retained as a valid kernel-granularity observation; zeros are not selectively
retried or replaced. Source hashes include both collector sources and tests.

The measurement output preserves the collector executable and C source under
`rss-collector/`. Raw metadata retains the actual compile command and build
paths as well as persistent paths and source/binary hashes. Both the executed
collector and preserved files are rehashed before a report is accepted.

The Zig custom bump obtains only its parser backing through
`std.heap.page_allocator.rawAlloc/rawFree`, with 16-byte alignment and explicit
allocation failure. Input remains on `init.gpa`, and parser bounds/live-carve
checks remain enabled in ReleaseSafe. Generic Allocator allocation/free would
splat all 64 MiB with undefined-byte safety values on both operations in this
toolchain; bypassing that backing-only policy avoids measuring those fills as
parser/arena work. This is still a custom bounded bump baseline, not a
`std.heap.ArenaAllocator` benchmark. Provider-correctness RSS smoke is separate
from performance timing samples.
