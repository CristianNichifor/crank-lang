# Arena configuration parser benchmark preparation

No benchmark measurements have been run. This directory is separate from the
unchanged linear and hashed ports/reports.

All four standalone C/Rust/Go/Zig arena ports exist and have each passed the
223 shared oracle/collision/workload cases in correctness-only runs. The combined
hosted collection/parser gate passed 1,108 conformance checks, 112 sanitizer
checks and 580 direct-Wasm coverage entries over 147 fixtures, with zero
unsupported fixtures. No performance samples are established by those checks.

All variants must implement the same byte grammar, diagnostic ordering/spans,
owned decoded fields, source-order digest and chained duplicate index. The index
is pre-sized from an upper bound on pair lines (lines starting with a name
byte, space or tab): half that count, at least 8 and at most 1,048,576
buckets, rounded up to a power of two. If that reservation fails, its carves
are released and the parser falls back to eight buckets. The index doubles at
two entries per active bucket, uses
`h = (31*h + byte) % 1000000007` from seven, and resolves full-byte collisions.
The shared independent oracle/collision/workload corpus is imported from
`tools/bench/benchmark_config_hashed.py`; it is not regenerated with a changed seed.

Parser-owned storage uses one explicit 64 MiB bump arena created after input is
read. Carves charge a 16-byte header plus 16-byte-rounded payload, including
zero-capacity descriptors. Logical releases decrement live carve counts but do
not reclaim bump space. Old growth slabs, composite temporaries and scratch
allocations remain charged. Input and I/O buffers stay outside this arena.

The ports mirror the Map's staged rehash: grow outer descriptors and empty
bucket owners, reserve target buckets, reserve scratch, then move whole entries.
Successful preparation carves survive later preparation failure. It tracks
initialized outer buckets separately from active buckets and releases every
live carve before arena destruction/output. Each accepted insertion hashes before duplicate lookup and again after optional
rehash. Unified and the ports validate each composite as UTF-8 once, before the
duplicate lookup: Unified in `from_bytes` inside `Map.add_bytes_in`, which then
moves the composite buffer into the index as its stored key. The ports still
copy the composite into a separately carved stored key without revalidating it.
The full-input UTF-8 pass and scanner precede per-entry allocation, as in Unified.

These are custom bounded bump implementations. The Rust port does not use
bumpalo, and the Zig port does not use `std.heap.ArenaAllocator`; those named
allocator baselines would be separate experiments. C and Rust own aligned raw
backing allocations; Zig uses `std.heap.page_allocator.rawAlloc/rawFree` for its aligned parser
backing and a custom typed carve wrapper; input remains on `init.gpa`. The raw
backing calls intentionally bypass generic Allocator alloc/free's ReleaseSafe
undefined-byte splats. Installed-source and pre-change binary inspection showed
those generic wrappers touched the full 64 MiB on both allocation and free,
which would add unrelated safety-fill work to this custom bump comparison. Go uses a zeroed GC-owned backing slab with up to 15 alignment
padding bytes outside its 64 MiB usable budget, integer-offset descriptors and
logical close before output; the GC decides when backing pages are reclaimed.
Go's input, runtime metadata and GC remain outside the parser arena. Rust uses
recursive typed drops; cleanup order/layout and Unicode implementations differ.
Zig adds explicit descriptor-size padding for its owned byte fields and index
slots so typed payload-size charges match native Unified's three-word buffers;
this is not a representation or compiler equivalence claim.

The implementations align logical capacity/growth and allocation order;
matching output alone does not establish matching work. Port representations,
Unicode implementations, checks and compiler optimization can still differ.
Document every remaining difference before measurement. Header layout used by
these standalone ports is an experiment implementation, not the language ABI;
reference ports do not implement general Arena token/generation APIs.

After the clean source checkpoint and final preflight, the commands are:

```sh
python3 tools/bench/benchmark_config_arena.py verify --output-dir /tmp/config-arena-verify
python3 tools/bench/benchmark_config_arena.py measure --output-dir /tmp/config-arena-measure --samples 5
```

Measurement requires the owner's clean frozen snapshot and quiet-window
clearance. Use a fresh directory. Record exact commands/tool versions and all
source/input/artifact hashes. Native process wall time includes startup, input,
output and cleanup. Wasm first/fourth guest time excludes Node startup,
compilation and instantiation; fourth calls have three checked warmups and do
not guarantee steady state. These metrics must not be compared directly.

No speedup, memory-footprint or equal-exhaustion claim is established by these
sources. Historical linear/hashed reports use different snapshots and machine
conditions and are not a controlled causal comparison.

Current measurement runs require a separate checked large-input RSS observation
for every variant. Linux `wait4` supplies the exact child process peak in KiB;
Wasm uses a fresh Node process/instance and first guest call. This is whole
process memory, including Node runtime, Go GC, input and backing allocations,
not parser live heap usage. These observations are outside timed samples.
Unsupported platforms or missing RSS abort before a performance report is
accepted. Historical reports are not rewritten.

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

Native incremental build measurements use format
`unified.config-arena-benchmark.v2`. The preflight records the initial native
object-cache state. Repeated build commands reuse the same output directory, so
Unified native results measure warm incremental compilation and relinking, not
historical full recompilation. After each native build timer stops, the harness
reads `.native-cache/build.json` and records its hash, object units and hit/miss
counts by round in `native_build_cache`. Source checking/emission and linking
remain inside the build command timer. Runtime protocols are unchanged.

Cold compilation needs a separate fresh-output experiment; it is not inferred
from these repeated-build samples. Go/Zig compiler caches also remain unmanaged.
Historical reports retain their original format/method labels and are not
rewritten. Source pins include `crank_lang/backends/c/native_build.py`, all root runtime headers and
the readonly/owning-key tests, documentation and example.

## Paired index A/B and structural counts

`tools/bench/benchmark_config_arena_ab.py` compares two Unified source trees (git refs or
directories) on the native and Direct Wasm report builds:

    python3 tools/bench/benchmark_config_arena_ab.py run --baseline origin/dev \
        --candidate HEAD --output-dir OUT --samples 5

Each tree is snapshotted and built with its own compiler. Before any clock is
read, both artifacts must match the oracle on all 223 cases (fourth-call
Direct Wasm checks use three warmups), and each tree's interpreter records
structural counts on the large input. Timed cells then run baseline and
candidate back to back, reversing the order on odd rounds. Linux wait4 peak RSS
and V8 `--trace-wasm-inlining` decision counts come from separate untimed
runs. `verify` stops after the clock-free checks.

`counts SOURCE... [--input small|medium|large]` prints only the structural
counts (index growths, key hashes inside and outside growth, UTF-8 validations
per insert, key and value bytes copied). They come from the reference
interpreter, so they are work counts, not timings. The large input takes about
three minutes per tree.
