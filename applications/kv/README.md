# Key-value store

Keeps keys and their values in one file, which is whole again after a crash at any
moment. The same program runs native and as a WebAssembly module.

```sh
./crank build applications/kv/main.crk --release --target native -o outputs/kv
cd applications/kv/sample
../../../outputs/kv/program plants.kv list

cd ../../..
./crank build applications/kv/main.crk --target wasm --wasi --wasm-backend direct -o outputs/kv-wasi
wasmtime run --dir=applications/kv/sample::. outputs/kv-wasi/module.wasm plants.kv list
```

Both print `sample.txt`:

```text
rose
tulip
```

## Usage

```text
kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch
```

| Command | What it does |
| --- | --- |
| `get` | prints the value and a new line |
| `set` | stores the value; the first `set` makes the file |
| `delete` | removes the key |
| `list` | prints the keys, sorted by their bytes |
| `compact` | writes the file again with the last value of each key alone |
| `batch` | reads `get KEY`, `set KEY VALUE` and `delete KEY` from standard input, one on each line |

`FILE` is in the working directory or beneath it. A key is 1 to 255 bytes of UTF-8
without spaces and control characters, a value at most 1048576 bytes, and the file at
most 64 MiB. The status is 0, or 1 when a key is not there, or 2 when the program stopped,
with the reason on standard error.

## Read-only checkpoint export

Use `export.crk` to take a sorted snapshot without giving the program any
file paths. It reads a complete store on standard input and writes a new
store on standard output. Use a separate, fresh destination. Redirecting
onto the source would truncate it before the program starts.

```sh
./crank build applications/kv/export.crk --target native -o outputs/kv-export
./crank build applications/kv/main.crk --target native -o outputs/kv
outputs/kv-export/program < applications/kv/sample/plants.kv > outputs/snapshot.kv &&
    outputs/kv/program outputs/snapshot.kv list
```

The snapshot retains the last live record for each key, including binary
values. Export validates the entire input before writing. A bad checksum,
an unfinished write or a malformed key stops the export with status 2 and
a diagnostic on standard error. Use the original store's recovery procedure
if a writer was interrupted. Only use the output after a successful exit,
since an output error can leave a partial snapshot.

Memory must hold the input, a map of live keys to record offsets and a
sorted array of offsets. Values are copied directly from the input to the
output. `tests/test_kv_export.py` compares the bytes against the independent
format model and exports the snapshot again on all four backends.

## The file

The file starts with `crank-kv 1` and a new line. Then one record follows another, and the
last one of a key counts. Numbers are 32 bits, lowest byte first.

| Bytes | Content |
| --- | --- |
| 4 | CRC-32 of the next 12 bytes |
| 4 | length of the key, plus 2^31 for a delete |
| 4 | length of the value |
| 4 | CRC-32 of the key and the value |
| | the key, the value |

## What a crash can do

A change only adds bytes at the end and is synced before the program ends with status 0.

| Found at the end of the file | What it is | What happens |
| --- | --- | --- |
| a record that the file is too short for | a write that did not finish | It does not count. The next writer removes it and says so. |
| only zeros | a file system that made the file longer before it wrote the data | the same |
| a whole record, or anything before the last one, whose CRC-32 is wrong | damage | Every command stops with status 2 and changes nothing. |

- `compact` and the removal of an unfinished write go through `dir.replace_file`: the
  old file or the new one is there at every moment. A crash can leave a
  `.crank-XXXXXXXX.tmp` beside it, which may be deleted.
- A batch is synced once, at its end. A crash keeps some first part of it.
- A file cut exactly between two records cannot be told from an older one.
- A crash that leaves the last record with its full length and a part of its data
  counts as damage, because it cannot be told from a disk that lost a finished write.

## Two programs at once

A writer uses `core:file_lock` to create `FILE.lock` exclusively and deletes it
when it finishes. While the marker exists, another writer stops with status 2.
A killed writer leaves the marker behind. Confirm that no writer is running
before removing it by hand. Readers need no lock because the file only grows
and `compact` puts a new one in its place.

## Memory

| What | Where | Why |
| --- | --- | --- |
| the value of a `get` on its way from the file | the heap-backed output buffer | reads directly into the bytes that will be written to standard output |
| the sorted keys of `list` and `compact` | an arena of the exact size, from a count of the keys and their bytes | two blocks, gone at once |
| the index, the records that wait for a write, the new file of `compact` | the heap | they grow, or have no honest fixed bound below 64 MiB; an arena gives no room back |

A batch reads standard input into one immutable buffer (at most 64 MiB).
For a key set in the current batch, the index remembers the value's offset
in that buffer. Later gets copy directly from the input even after a flush.
This uses four bytes of padding in the 16-byte index value on x64 and
requires no second copy of the input. A flush never changes which value a get sees.

A batch holds the writer lock from before the scan until after the final
sync. Appends leave the validated prefix unchanged. For a key found in the
index, `get` uses the latest `set` in the batch first. Otherwise it copies
the value from the final scan window if the record is still there, falling
back to a positional read for earlier records. A deletion removes the
index entry, so it cannot expose an older value. After repair the writer
reopens and scans the replacement before reading batch commands.

The scan asks for the size of the open file and leaves 16 extra bytes
to probe for the next header. If that fits in 576 KiB, it initializes
only that much. A larger or unavailable estimate starts with the full
1,152 KiB window. If reads fill a smaller window, it can grow once to
the same limit, even with the buffer's doubling rule. Only a read
returning zero establishes EOF.

The window keeps up to 1,152 KiB of existing storage live alongside the
batch input. An empty index, a standalone command or a repair releases
the window after scanning. If the scan slides the buffer to check for
another header at EOF, it can also finish with no records in the window.

The [batch index](store.crk) starts with room for roughly one key per
64 bytes in the first read, rounded up to a power of two between 64 and
16,384 entries. It can grow beyond that. If the larger initial reservation
fails, the program retries with 64 entries. Long values or many versions
of one key can make this estimate high. With 32-byte entries and two
8-byte slots per entry on x64, reserving 16,384 entries instead of 64
requests an extra 765 KiB. Together with a full retained window, that
can account for 1,917 KiB of extra capacity in a sparse log. Resident
memory depends on which pages the process uses and how the allocator
handles them.

Batch output and pending records each flush at 64 KiB. After a successful
write, the program empties the buffer and reuses up to 128 KiB of capacity.
It replaces larger buffers so an unusually long value does not determine
the memory cost of later commands. A batch deletion checks membership
and removes the index entry in one probe sequence. A missing key needs
no space for a tombstone. If the record cannot be appended, the batch
stops, writes earlier complete records and discards its index.

Files end by `defer fs.discard`, because `FileAccess` is `MustConsume`. The lock ends by
`defer` too and not by a `Cleanup` type: deleting it needs `ref DirectoryAccess`, a record could not
hold a `ref` when this was written, and `drop` gets nothing but the value. A record may hold one now
(`tests/pass/reference-fields.crk`; `tests/reject/capability-drop-guard.crk` is a guard that is still
refused), so a guard is possible; the program was not changed.

## Batch measurements

[PR #454 paired trials](https://github.com/CristianNichifor/crank-lang/actions/runs/52458853058)
compared the changes against `8cf241804` on one Linux x64 runner. The
medium batch started with 10,000 keys and ran 100,000 commands. Its
initial log fit in the scan window. Separate whole-process traces counted
14,089 `pread64` calls on the base and 2 on the candidate. Both made
8 `read` calls, 113 writes and one `fsync`. These counts include process
startup. The large batch started with 100,000 keys and ran a million
commands, with more of the initial log outside the window.

| Mixed batch | Native median ms, base → candidate | Native peak RSS KiB, base → candidate | Clang Wasm time ratio | Direct Wasm time ratio |
| --- | ---: | ---: | ---: | ---: |
| Medium | 17.077 → 12.750 | 6,272 → 6,664 | 0.563 | 0.666 |
| Large | 219.481 → 214.045 | 43,248 → 44,124 | 0.948 | 0.990 |

Native peak RSS rose by 392 KiB and 876 KiB respectively. Wasm ratios
are medians of paired candidate/base guest times. The 95% interval for
large Direct Wasm was 0.949–1.010, leaving the direction uncertain.
The trial measures the combined revision, including index sizing.
See the [measurement guide](../../docs/guides/bench-measurement.md#paired-kv-command-trials)
for the timing, memory and instruction checks.

## Against C

`benchmarks/programs/kv/main.c` uses the same file format, messages and exit codes.
The C port reads file-backed values through a scratch buffer. `tests/test_kv_benchmark.py`
runs both on the cases of `kv()` in `tools/bench/benchmark_programs.py`, whose answers
come from the model in `oracle.py`, and compares the stores that they leave. The
Cachegrind job counts the instructions of both on a batch of 100,000 lines
(`scripts/bench_cachegrind.py`); the write and the sync are calls of the system, which
it does not count. The job fails when the Crank build executes more than 1.25 times
the instructions of the C port.

An earlier count on one laptop, one run each on that batch (10,000 keys in the store): 76,779,381
user-space instructions for the Crank release build and 67,438,009 for the C port, 1.14
times as many. Both gave the same output and left the same store. The counter of the
processor gave it, through `tools/icount.c`, not Cachegrind:

```sh
python3 scripts/bench_cachegrind.py build --tree . --out OUT --workloads kv
clang -O2 tools/icount.c -o icount
mkdir run && cp OUT/kv/files/s.kv run && cd run
../icount count.txt ../OUT/kv/unified-release/program s.kv batch < ../OUT/kv/input > /dev/null
```

## Competitor comparison

The [program benchmarks](../../tools/bench/benchmark_programs.py) run the
Crank native debug and release builds, C, Rust, Go, Zig, Blood, Goose
and both Crank Wasm backends against the same twelve cases in CI.
Each run has its own working directory with the same initial store
bytes or an absent store. The [Python model](oracle.py) computes the
expected exit status, standard output and final store. The runner compares the entire directory by filename and
SHA-256, including the records committed before a malformed batch line.
A stray lock file fails the check. A rejected batch may stop reading early.

Only the three mixed batches are timed. They start with 200, 10,000 and
100,000 keys and issue 2,000, 100,000 and 1,000,000 commands respectively.
Fixture setup and final verification are outside the clock. Native timings
include process startup. Wasm timings cover one guest invocation in a fresh
Node instance with filesystem operations enabled in the temporary directory.
The debug build and interpreter supply correctness checks only.

Each timed launch runs one `batch` against an existing, complete log.
[Crank](main.crk) and [Blood](../../benchmarks/programs/kv/main.blood)
open the append handle once, buffer records and standard output separately
at 64 KiB, and sync the log once at the end of a successful batch. These
inputs never trigger repair, compaction or atomic file replacement.
The untimed `longest-value` case reads a key before and after a log flush,
then overwrites, deletes and recreates it. The model checks the answers
and every appended record, including the tombstone. Final bytes alone
cannot establish how a port behaves during a crash.

The read paths differ. Blood retains the log in memory and copies values
from it. In Crank at `2db3cdfcb`, `get` used `fs.read_at` for nonempty
values already in the file, including those flushed earlier in the batch.
[Crank](store.crk) can now reuse bytes from the batch input for values
set earlier in that batch and the last scan window for unchanged records.
About half the mixed commands are reads.
Compare system CPU time alongside peak memory for the same input size.
System time alone cannot identify which calls cost the most, and
Cachegrind instruction counts exclude work inside the kernel.

The [full CI comparison](../../docs/guides/ci.md#competitor-benchmarks)
uses Linux x86-64-v3 for the pinned Blood compiler. The local KV suite
requires Go 1.25 or newer and either macOS or Linux with `/proc/self/fd`.
The Wasm runner needs the Node filesystem adapter and the Zig port uses
POSIX `openat`. On Windows or with older Go,
the default program suite skips KV and reports why. Explicit `--workloads kv`
fails before any build on unsupported hosts.

## What it may do

| Guard | What it stops |
| --- | --- |
| `[permissions]` in `crank.toml` | `log/`, which takes the untrusted bytes apart, uses nothing of the host; the rest uses files, input, output and arguments. Anything more is E410 at compile time. |
| `host.files` | No path leads out of the working directory. |

`tests/test_kv.py` checks these limits and cuts the last record at every byte.
Its native `test_writer_holds_lock_across_repair_and_reopen` starts with a
partial delete of `b`. It waits up to 30 seconds for the repair diagnostic
and keeps the batch input pipe open. A reader still sees `b` as `2`, while
`set` and `compact` exit with status 2. After killing and reaping the writer,
the test checks that the lock still blocks compaction. It removes the stale
marker, compacts, checks the exact sorted records and reopens for another write.

```sh
python3 -m unittest tests.test_kv
./crank test --backend all applications/kv/checks.crk
```
