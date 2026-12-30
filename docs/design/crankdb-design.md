# CrankDB v0.1, a wide-table database workload

Status: proposal.

- Not built: the database engine, durable transactions, protocol adapters
  and qualification with a second compiler. The scan benchmark exercises
  one layout and predicate.

Can a writer commit small batches while readers scan a consistent snapshot
of a 1,500-column table within a fixed working set? This is the hybrid
transactional and analytical processing (HTAP) question for CrankDB. Start
with one machine, one writer and integer columns. Measure the effect of
compaction on both commit latency and scan throughput. Distribution, general
SQL and a stable storage format are outside this experiment. **v0.1 names
the proposal.** It sets no release date or Crank 1.0 requirement.

## One engine, three native profiles

Build three small [entry files](../reference/project-entry.md) in this order.
The names describe the application. Crank's `hosted`, `bounded` and
`freestanding` build profiles still control resource use independently.

| Milestone | Proposed entry | Evidence to advance |
| --- | --- | --- |
| CrankDB-Col | `col/main.crk` | Read-only analytics matches a row scan. A separate bulk loader publishes whole generations. |
| CrankDB-Row | `row/main.crk` | Indexed lookups and durable batches agree with a simple model through crashes. |
| CrankDB-Hybrid | `hybrid/main.crk` | Scans and updates share a snapshot rule through concurrent compaction. |

Share a kernel for schema checks, key comparison, byte decoding, predicates
and aggregates. Keep it independent of either physical layout and all host
I/O. Share publication and recovery code among the hosted writers. Col
imports page scans, Row imports the primary index and log, and Hybrid
composes both with visibility and compaction. This keeps the two simpler
profiles useful as independent checks on Hybrid. The cost is maintaining
three builds and testing every supported format transition.

Use direct calls in the single-layout entries. [Crank specialization](../../SPEC.md#static-rules)
supports `comptime T: Type` and bounded `comptime N: usize` on functions.
A `TableEngine` enum value cannot be a compile-time parameter. In Hybrid,
a runtime table tag could select a row, column or merged plan once per
operation, outside the row and lane loops. Keep one mixed table first.
Add per-table choice only if a workload needs it.

**Artifact checks.** Compare each release build with its minimal standalone
kernel under identical flags and exports. Inspect the module graph, emitted
C, native symbols and disassembly, plus Wasm imports and call sites. Check
for unwanted modules and indirect calls in hot loops. Compare section sizes,
allocations and executed counts before and after adding an unused profile.
Verify dead code removal and dispatch cost for each artifact. Treat
15–30 KB as a hypothesis for a freestanding scan export. For each Wasm
emitter report exact raw and stripped module bytes, exports, features
and linear memory separately. No whole-engine
size follows from that experiment.

## Ownership and trust

Keep the small reproducer, comparison programs, independent oracle and
compiler regression tests in `crank-lang`. Keeping an engine prototype
under `applications/` would let one commit test both compiler and engine.
A separate `CristianNichifor/crankdb` repository would let the engine,
file format, clients and recovery corpus evolve on their own schedule.
If split, pin both revisions and the corpus digest in each qualification
run. Keep compiler tests runnable offline without a database checkout.

Repository placement and licensing remain open decisions.
[Crank's license](../../LICENSE) offers Apache-2.0 OR MIT for original work
here. Options for a separate engine include matching that choice, selecting
one of those licenses or reviewing a different license separately. Track
the provenance and notices of any reused files.

The zero-dependency goal covers engine code written in Crank with the
bundled runtime and library. Record the compiler, native C toolchain, OS
and test clients separately. Follow the [layering rules](../../ROADMAP.md#standing-rules).
Keep database logic in application modules. Pass storage explicitly. Give
the hosted coordinator a directory grant and the adapter a separate socket
grant. The scan needs neither. Trust the launcher, runtime, exclusive control
of the store directory and the qualified filesystem's sync guarantees.
Treat file contents, counts, offsets and client bytes as untrusted. Checksums
detect damage but cannot establish who wrote a file.

### On-disk compatibility

Give each manifest a format version, table ID, schema ID, layout tag,
required feature bits, generation and committed sequence. Encode integers
with explicit widths and byte order. Validate each referenced object's
identity, length, checksum and codec before use. Reject unknown versions,
features and unsupported layouts before serving reads or writes. A Col
reader must refuse a Hybrid table with pending changes to avoid stale reads.

Initially switch layouts only offline. Stop writes, recover the source,
export one committed snapshot and build a fresh destination. Validate
schema, key uniqueness and rows against the source before publishing.
Keep the source for rollback until the switch is durable. Changing an entry
file or flipping a tag cannot migrate data. Test refused opens and crashes
during conversion as well as successful round trips.

## 1. CrankDB-Col

CrankScope compares the [hosted Crank scan](../../benchmarks/bench_wide_htap.crk)
with [C and Rust peers](../../benchmarks/crankdb/). On Linux,
`python3 tools/bench/crankdb.py --profile smoke` tests 257 rows.
The [driver](../../tools/bench/crankdb.py) also offers `chunk` (65,537 rows)
and `full` (100 million). It times whole native processes including startup,
generation, selection, scanning and output. It generates columns directly.
Transposition, zone maps, codecs and disk access are separate experiments.

Supply one canonical decimal row count from 1 through 100,000,000 followed
by LF. Cell values are `(17 * row + 31 * column + 7) % 1024` from zero-based
indices. Select rows whose first column is below 256. Check rows, columns,
chunks, pages, matches, the sum of all cells and the selected sum weighted
by one-based column number against the [independent oracle](../../tools/bench/crankdb_oracle.py).
The repeated distribution makes exact answers cheap to verify. It says
little about compression on real data.

| Uncompressed `u64` payload | Size |
| --- | ---: |
| One column of a 65,536-row chunk | 512 KiB |
| All 1,500 columns of that chunk | 750 MiB |
| One 256-row page across all columns | 3,072,000 bytes |
| 100,000,000 rows, 390,625 pages in 1,526 chunks | 1.2 TB decimal |

The [64 MiB ceiling](../../SPEC.md#memory-limit) applies per allocation.
Use a chunk as a logical row range. Within each page, group values by
column (PAX), with a stride of 256 elements even in the final page. Reuse
384,000 slots and scan only live rows. The 1.2 TB figure measures logical
payload. Report resident memory and actual disk reads separately.

### From the benchmark to a kernel

1. Transpose row input in tiles into caller-owned pages. Validate dimensions
   before computing offsets. Compare a scalar reference with a
   [freestanding](../reference/freestanding.md) scan over borrowed slices.
   Keep large pages off the stack. A [fixed region](../reference/fixed-regions.md)
   uses local frame space. Verify the native object and the import-free,
   fixed-memory artifacts from both Wasm emitters.
2. Build min/max zone maps while ingesting. Let the hosted loader
   use a bounded [`Slab(T)`](../../SPEC.md#slabs-and-ids) for copyable descriptors.
   Obtain each branded `Id(T)` from `slab_push` and discard it before
   clearing or moving the slab. Persist checked offsets and rebuild IDs
   on load. Skip a page only if verified bounds exclude every match.
   Recompute untrusted summaries from validated values or scan the page.
3. Try dictionary codes, run-length encoding and bit packing separately.
   Cap dictionary size, reject invalid codes and widths, and require runs
   to sum exactly to the live count. Bound decoded output before writing.
   Fall back to plain encoding when smaller. Compare size and decode time
   on clustered, random, skewed and incompressible data.
4. Compare scalar and [128-bit vectors](../../SPEC.md#explicit-simd)
   from `base:simd` (two `u64` lanes), including scalar tails. Lane
   comparisons live in `core:simd_mask`. Keep vectors internal. Test
   [`align(64)`](../../SPEC.md#field-alignment) on a record field holding
   a block, charging padding and extra allocator bytes. A slice by itself
   promises no such alignment.

**Gate.** Compare complete results with a plain row scan on empty kernel
input, single rows, page and chunk boundaries and their neighbors. Test
rejections, codec round trips, exhausted scratch and slab capacity. Enforce
[project budgets](../guides/project-budgets.md) with `crank check --budgets`,
starting with zero unsafe blocks in the kernel. Separately test peak live
heap and failure under `--memory-limit`. Include input, output, masks,
metadata and worker scratch in the working-set calculation. Report stack,
Wasm pages and peak RSS separately.

### Append-only bulk ingest

A read-only scan validates immutable pages without repairing files. Give
the hosted reader only read access. A separate hosted loader has write
access and needs a crash contract even if it never changes an existing
row. Serialize loads. Require fresh keys and a unique batch ID. Validate
each batch and write immutable segments under fresh names. Sync their
contents and names before publishing a manifest for the whole batch.
Follow the [manifest publication rule](#crash-contract) below. Readers
pin one manifest and ignore unreferenced files.
After a crash require either the previous snapshot or the whole new batch,
with every acknowledged load present. Test cutoffs at every write and sync
and a retry after a lost reply. This path needs no per-row update log.

### Evidence for a performance change

Use the [count gate](../../tools/bench/bench_changed.py) on a fixed small
input across revisions. Keep executed Wasm costs separate by emitter and
collect native instructions where counters are available. Missing counts
remain unmeasured. Use the same input and work for paired Crank, C and Rust
runs. Follow the [measurement rules](../../ROADMAP.md#application-performance)
for raw samples, uncertainty, hardware, flags and cache state. CrankScope
timings alone cannot establish count parity. Reserve the 100-million-row
run for a separate scale trial. No full-scale result is claimed here.

Before proposing wider SIMD, isolate generation, transposition, decoding
and scan time. Inspect emitted operations and measure bandwidth. Require a
repeatable gain from a wider peer implementation on the same scan, with
equivalent checks and tails. A language change also needs a portable fallback,
four-backend differential tests, diagnostic and sanitizer coverage and a
count comparison showing no cost to unrelated programs.

The C and Rust ports compare the same generated scan. To compare database
products, match the query, data distribution, result, durability, cache
state, concurrency and resource limits on named versions. Treat market
demand as a separate question for users with reproducible workloads.

## 2. CrankDB-Row

Use the [table store](../../applications/table_store/README.md) as a recovery
test precedent. Serialize updates by key in atomic batches with increasing
sequence numbers. Reserve space before committing. Append versions and
delete markers to a capped hot [arena](../reference/arenas.md). Use a bounded
primary-key index into row versions. Reject duplicate keys within a batch.
Stage index changes before writing the log and publish the index only
after commit. Rebuild it from a row checkpoint and the committed log after
restart. When the arena fills, checkpoint to fresh row files or refuse the
next batch before mutation. Keep the column path out of this build.

### Crash contract

1. Append a framed, checksummed batch to the write-ahead log (WAL). Include
   format version, batch ID, sequence and length. Use `fs.sync` for the file
   and `dir.sync` for any new name.
2. Publish a small checksummed manifest naming the checkpoint files,
   checkpoint sequence and committed WAL range via [`dir.replace_file`](../../core/dir.crk).
   Require explicit `dir.sync` of the parent. Only then expose and acknowledge
   the batch. Refuse durable mode where directory sync is unsupported.
   A sync error after rename leaves an uncertain outcome. Stop writes,
   retain both generations and reopen before retrying.
3. Recover from the published manifest. Validate version, lengths, checksums
   and sequence continuity through the committed end. Replay each batch
   after the checkpoint once. Fail closed on missing or damaged committed
   bytes. Discard any unpublished suffix before appending. A lost reply can
   leave a committed batch. Reconcile by batch identity before resubmission.

**Gate.** Run the same state machine against a simulator and real files.
Inject a logical clock. Record its ticks, [RNG seed](../reference/random.md), schedules
and fault positions. Inject short and torn writes, allocation failures,
failed syncs and crashes on either side of each publication step. Compare
with a simple ordered model. Every acknowledged batch survives, every
visible batch is whole, a second recovery agrees, and the rebuilt index
agrees with a full row scan. Replay traces on disk with process kills.
Record filesystem and device assumptions separately from simulation.

## 3. CrankDB-Hybrid

Pin an immutable cold generation, sealed hot segments and a committed
sequence for each reader. For each key take the newest visible version
across both stores. Resolve updates and tombstones **before** filtering.
If an update changes a matching value into a nonmatch, skipping its
page must never resurrect the old value. Maintain key visibility even
for pages excluded by zone maps. Cap outstanding readers and apply
backpressure when pinned generations exhaust space.

Compact a pinned prefix into fresh column files. Sync files and names
before publishing the replacement manifest. The writer preserves every
later commit in its WAL range. Remove superseded files and reset arenas
only after durable publication and release of the final reader. Drop
tombstones only when no older value can reappear.

Bound the queue, worker count and scratch per worker. Join disjoint jobs
before publishing. Test the sequential path first. With `--memory-limit`,
tasks run on the caller. A separate hosted native NVMe trial can use
[`--parallel-io`](threads-and-task-io.md#parallel-file-io) for eligible
groups of 2 to 32 independent regular files with stable inputs and disjoint
destinations. Require independent failure budgets. The option excludes
`--memory-limit`. Enforce explicit application caps there. Verify actual
overlap, fallback and cold versus warm reads.

**Gate.** Replay the Row fault corpus with compaction paused at every
publication boundary. Compare each pinned query with the model at its own
sequence. Force updates and deletes across hot and cold generations.
Measure point reads, writes and scans alone and together, including p99
commit latency, scan rows per second, compaction backlog and peak space.

## Later adapters and compiler qualification

Start with a loopback PostgreSQL v3 simple-query subset for an explicit list
of statements and types. Bound connections, frame lengths, deadlines and
queued output. Reject unsupported startup modes and requests. Test fragmented
messages, cancellation and slow clients. Keep Arrow record-batch output
separate. Check schema, buffer lengths, offsets, validity bits and lifetime
with an independent reader. Compare decoded rows from both interfaces to
the same pinned snapshot. Consider a Parquet import or export adapter only
after selecting types, encodings and codecs and testing independent files
in both directions. The PAX layout establishes no interoperability with
either format. General compatibility and public deployment need separate
qualification.

Today the Python compiler is the reference. Run small portable cases on the
interpreter, native, Clang Wasm and Direct Wasm. Record host-only tests and
exclusions explicitly. The [parser prototype](../internals/selfhost-parser.md)
accepts a limited subset. The [release and performance gates](full-language.md#after-the-language-release)
still precede self-hosting.

When a self-hosted compiler can build the application, use **one unchanged
Crank source tree** with both compilers. Pin dependencies, flags, targets,
grants and test traces. Compare diagnostics, query bytes, simulator events,
failure classifications and recovered snapshots. Cross-read stores in both
directions. Rebuild from clean paths and compare artifact hashes within
each pinned toolchain. Check successive bootstrap stages separately. Report
compiler time and memory apart from database performance. Keep the first
divergent trace as a regression case before claiming parity.
