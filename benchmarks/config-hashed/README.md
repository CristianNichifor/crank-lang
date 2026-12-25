# Hashed configuration parser benchmark

This is a new algorithm experiment. The linear parser, its standalone ports and
all archived reports remain unchanged. The hashed parser retains the same byte
grammar, diagnostic spans, owned decoded fields, source-order summary and digest.

Every implementation adds a separate chained duplicate index
([config_hashed.crk](config_hashed.crk) in Crank). Its owned key is
`section bytes + NUL + key bytes`; names contain no NUL, so this encoding is
unambiguous. The index starts with eight buckets and hashes bytes with
`h = (31*h + byte) % 1000000007`, starting at seven. Bucket counts are powers of
two; growth begins at two entries per active bucket. Full byte equality resolves
collisions. This is not a cryptographic hash and gives no worst-case complexity
guarantee. Index storage adds allocations and memory usage versus the linear
parser; equal fixed-memory capacity is not claimed.

For each syntactically valid pair, all ports allocate a temporary composite key,
validate/hash it, detect duplicates, attempt non-fatal index rehash, copy the key
into index-owned storage, and insert it before allocating/decoding the entry's
section/key/value fields. Duplicate detection precedes value decoding. Under
memory pressure, temporary/index allocation can fail before a duplicate is
reported, unlike the allocation-free duplicate scan in the linear parser.

The implementations are semantically equivalent, not allocation-identical.
Unified relocates rehash entries through a reserved scratch buffer; the native
ports partition bucket entries directly. The ports prepare new outer/target
storage, whereas Unified may retain empty inactive buckets after failed rehash
preparation. These choices affect memory traffic, peak storage and OOM behavior.
Rust additionally uses its standard vector/boxed-byte representations, and Go
uses GC. Do not attribute timing differences solely to the compiler or language.
Unified's current rehash performs additional scratch allocation and descriptor
copies; per-insert representation and validation/copy costs also differ. This
is a library/algorithm-implementation plus compiler comparison.

Timed Wasm builds use the hosted defaults with growable memory: no
`--wasm-memory-pages` limit is supplied. The harness decodes each emitted memory
section and records its initial/maximum page counts in `wasm_memory` in the raw
JSON and in the report (one page is 65536 bytes). An absent maximum is recorded
as null, not as unlimited usable memory. The 2-, 16- and 64-page correctness/OOM
probes are separate tests, not the benchmark memory configuration.

From the repository root, after sources and tests freeze:

```sh
python3 tools/bench/benchmark_config_hashed.py verify --output-dir /tmp/config-hashed-verify
```

Measurement requires a clean committed snapshot and explicit user clearance for
a quiet machine. Do not start it as part of implementation or verification:

```sh
python3 tools/bench/benchmark_config_hashed.py measure --output-dir /tmp/config-hashed-measure --samples 5
```

Use a fresh measurement directory. The harness refuses to overwrite an existing
raw report. All seven variants run the same three workload byte strings as the
linear benchmark. Additional untimed preflight cases include 240 keys congruent
modulo 1024, a late duplicate, and an invalid escape that takes precedence over
duplicate detection. Expected output comes from the independent linear grammar
oracle. Wasm preflight checks three warmups and a fourth call for each timed
workload, in addition to fresh calls.

Five seeded rounds independently shuffle build and execution order. Native
process wall time includes startup, input/output and cleanup. Wasm first/fourth
guest times exclude Node startup, module compilation and instantiation, which
are recorded separately. Fourth calls follow three checked warmups and are not
guaranteed steady state. Never compare native process time directly with guest
time. Report medians and observed min/max, source/input/artifact hashes, exact
commands, tool versions and raw samples. Recheck all hashes after the run.

OS caches and runtime allocators differ; Go uses GC and has different OOM
behavior. Artifact sizes include runtime/debug metadata. Current measurements
require one separate large-input, first-call/process peak RSS observation per
variant from Linux `wait4` of the exact target child. KiB values include the
whole process, Node runtime and Go GC; they are not live parser heap. Collection
failure aborts measurement, and unsupported platforms fail before timing starts.
Historical records without RSS remain missing data and are unchanged.
Wasm allocation without splitting/coalescing can fragment despite
leak-free cleanup; repeated-instance recovery does not promise original capacity.
Historical linear reports have different snapshots and machine conditions, so
they are not a controlled causal comparison with this run.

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
