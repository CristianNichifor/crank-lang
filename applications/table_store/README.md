# Table store

Ordered tables of keys and values in one file. A change, also a batch of a million lines,
applies wholly or not at all, whatever moment the program or the machine stops at.

```sh
./crank build applications/table_store/main.crk --release --target native -o outputs/table_store
outputs/table_store/program shop.db put fruit apple green
outputs/table_store/program shop.db scan fruit --from a --to b
```

The [SQLite store](../sqlite_store/README.md) implements the common commands against an
optional native SQLite database. A `dump` from either store can be loaded by the other's
`batch` command. Run `check` with the program that owns the file format.
The [SQLite check](../sqlite_store/README.md#checking-a-store) validates
SQLite integrity, the store schema and its rows.

## This one or `applications/kv`

| | [kv](../kv/README.md) | table_store |
| --- | --- | --- |
| finds a key by | an index of all keys, made at each start | a search tree in the file |
| memory | grows with the number of keys | fixed, 8 MiB of pages by default |
| order, ranges, several tables | no | yes |
| a batch that is cut off | keeps its first part | leaves nothing |
| a small change | adds one short record | adds at least one page of 4,096 bytes |
| size of the program | small, one format of record | more than twice the code |

Take kv for some thousand keys, for values that are written far more often than read, or for a
file that another program should read easily. Take table_store for ranges, for a file that is
larger than memory, or when several changes belong together.

## Usage

```text
table_store [--memory MIB] FILE COMMAND
```

| Command | What it does |
| --- | --- |
| `get TABLE KEY` | writes the value |
| `put TABLE KEY VALUE` | sets a value; makes the file and the table when they are not there |
| `delete TABLE KEY` | removes a key, and the table with its last key |
| `drop TABLE` | removes a table |
| `tables` | each table and the number of its keys |
| `lookup TABLE` | reads keys from standard input, a line each, and writes those that are there with their values |
| `scan TABLE [--from KEY] [--to KEY] [--limit N]` | keys and values in the order of their bytes; `--to` is not included |
| `count TABLE [--from KEY] [--to KEY] [--limit N]` | how many `scan` would write |
| `batch` | reads changes from standard input and applies all of them as one |
| `import-csv TABLE` | applies key and value pairs from standard input as one change |
| `export-csv TABLE [--from KEY] [--to KEY] [--limit N]` | writes the rows selected by `scan` as CSV on standard output |
| `dump` | everything, as the input of a `batch` that makes it again |
| `compact` | writes the file anew without what was replaced |
| `check` | reads every page in use, and verifies checksums, order, bounds and counts |

A line of a batch is `put`, `delete` or `drop`, the table, the key and the value, with a tab
between them. The value is all that follows the third tab. The last line can omit its newline.
Inside a batch, deleting an absent key or dropping an absent table has no effect.

If reading, parsing or applying a line fails, the diagnostic gives its line number starting at 1.
After a successful rollback, the command reports `nothing of the batch was kept` and exits with
status 2. A first batch can leave an empty store on disk.

`import-csv TABLE` reads CSV without a header. Each record must have exactly two
fields, a key and a value. Quote a field containing a comma or double quote.
Double a quote inside a quoted field. The store limits below apply after
decoding. An empty value is allowed. A repeated key takes its last value.
LF and CRLF end records. The last record may omit its line ending. Empty
input makes no changes to the rows.

CSV input errors identify the record and field, counting from 1. A quoted
newline stays in its record. A missing value field points to field 2 and
an extra comma after the value points to field 3. Quoting errors and a
missing LF after a record CR identify the field being read. For example,
an open quote in the second value at EOF reports
`record 2, field 2: unterminated quoted CSV field`.

```sh
printf 'pear,green\napple,"red, sour"\n' | outputs/table_store/program shop.db import-csv fruit
```

A malformed record or invalid field stops the import with status 2 and leaves
all previous rows unchanged. As with `batch`, the first import creates the
store before reading input, so it can leave an empty store on failure.

`export-csv TABLE` writes two fields per record without a header. Records end
in CRLF. The export preserves the original bytes, including empty values.
As with `scan`, keys are ordered by their bytes. The range includes `--from`
and excludes `--to`. The command streams up to `--limit` matching rows.
A zero limit or an absent table in an existing store produces no output and succeeds.
If a read or write fails, discard any partial output.

```sh
outputs/table_store/program shop.db export-csv fruit > fruit.csv
outputs/table_store/program backup.db import-csv fruit < fruit.csv
outputs/table_store/program shop.db export-csv fruit --from apple --to pear --limit 10
```

Status 0 indicates success. A missing key or table gives status 1 for
`get`, `delete`, `drop` and `lookup`. Other failures give status 2
with a diagnostic on standard error.

| Limit | |
| --- | --- |
| name of a table | 1 to 64 bytes of UTF-8 without control characters |
| key | 1 to 512 bytes without control characters |
| value | 1 MiB, without a line end |
| `--memory` | 1 to 32 MiB, for pages and pending batch or CSV changes |

## What a crash can do

Pages are only added to the file. A change syncs the file before the program ends with status 0.
A change that fails, also in its last sync, is cut off again before the program ends with status 2. When the disk
refuses that as well, the message says that the change may be there or not: the next command shows which.

| Found at the end of the file | What happens |
| --- | --- |
| a change whose last page is missing or broken | It does not count. The next writer cuts it off, and `check` counts its pages. |
| a broken page, and after it a page of a later change | Damage: every command that needs it stops with status 2 and changes nothing. |

- Damage to the pages of the *very last* change looks like a change that did not finish, and
  that change is lost without a message. No checksum can tell the two apart.
- `check` finds damage in pages in use. Pages that were replaced are not read.
- A program that is killed leaves `FILE.lock` behind: delete it by hand when no writer is running.
  A killed `compact` also leaves `FILE.new`, an unfinished copy. No command reads it, and the next
  `compact` replaces its name with a newly created file after recovering the store.
  If recovery fails, the previous copy stays untouched. A hard link at `FILE.new`
  is removed without writing through it.
- `compact` syncs the trees before writing the last checkpoint. It then syncs and closes the
  new file before renaming it over `FILE`. A failure through the rename leaves the original
  in place. The command reports the first error and tries to remove `FILE.new`.
- After renaming, `compact` syncs the directory where supported
  (`dir.Publication.SyncParentIfSupported`). A directory sync failure other than
  `SyncUnsupported` gives status 2. The new file is already visible. Its name may be lost
  on power failure if the directory sync failed or was unsupported.
- Readers need no lock: what they read is never changed, and `compact` puts a new file in place.
- **`compact` gives the file the default permission bits.** Set them again if they were
  narrower, or keep the file in a folder of its own that others cannot enter.

## The file

Pages of 4,096 bytes; numbers have their lowest byte first. Each page starts with 32 bytes:

| Bytes | Content |
| --- | --- |
| 4 | CRC-32 of the rest of the page |
| 1, 1, 2 | kind; level in the tree, or flags of a log page; number of cells |
| 4, 4 | number of this page; number of the checkpoint before it |
| 8 | number of the change that wrote it |
| 4, 4 | bytes in use; 0 |

| Kind | Body |
| --- | --- |
| checkpoint | `crank-table-store 1`, and the root of the tree of tables |
| leaf | keys in order, each with its value, or with its first value page when both together are longer than 1,000 bytes |
| inner | page numbers beneath, each with the first key there |
| value | a part of a long value |
| log | a part of the lines of one change |

A checkpoint names a tree of tables, and that tree names the root of each table. A change goes
to the log. When the log has 256 pages, or a change is large, the changes are sorted and
merged into the trees: pages on the way to a changed leaf are written anew and all others are
kept. The new pages are synced before the checkpoint that names them. A page can only name pages
before it, so a file made to do harm has no circles.

The design follows textbook descriptions of B-trees, copy on write and write-ahead logs. The CRC-32
is the one of `applications/kv`.

## How the code is divided

| Folder | What it does | May use |
| --- | --- | --- |
| `pages/` | takes the bytes of a page apart; changes that are not in a tree yet | nothing |
| `store/` | cache, trees, log, recovery, `check` | the open files |
| `main.crk`, `options.crk`, `input.crk` | commands, arguments, lines | files, input, output, arguments |

A file is untrusted. The pager verifies every requested page before use and reports damaged pages.

## Experimental leaf read window

An ordinary scan still reads one missing page at a time through the cache.
Place `--scan-window auto` before any other arguments to group up to four
consecutive leaves named by the same checked parent. A gap, the end of
the parent or a tree with a single leaf stops the group. A short range
can still leave fetched pages unused. Use `--scan-window 4` to try
four-page reads regardless of sibling order.
Use `--scan-window 1` for the one-page control. Only `scan` accepts this option.

```sh
outputs/table_store/program --scan-window auto shop.db scan fruit --limit 20
python3 applications/table_store/bench/measure_scan.py outputs/scan-window 100000 --runs 6 --scan-window
```

All three modes reserve the last four existing page frames for leaf reads.
The remaining 16 sets serve inner pages and long values. On a window miss
the pager reads the requested page and up to three following whole pages,
stopping at the file boundary. The control fetches the requested page alone.
The pager checks a prefetched leaf only when the cursor requests it.
A damaged leaf the cursor never requests cannot fail the scan. To find the
exclusive `--to` boundary the cursor can request a leaf even when none of
its keys appear in the output. A `--limit` reached on the preceding leaf
stops the scan before that request. If the wider read fails, the pager
retries the requested page alone.

On success the command reports window statistics on standard error. Each
successful window fill contributes the number of pages fetched. A page
counts as used once per fill when the cursor requests it. The difference
is waste, including pages still unused at the end of the scan. Retries
count failed wide reads. The totals exclude partial transfers from those
failures, other cache traffic and kernel read-ahead. Fills count logical
requests and may take several system calls.

The benchmark adds a separate alternating pair of native scans over the
same compacted fixture. Compare `scan_window.results.window_1` with
`scan_window.results.window_4`. Both include the cost of writing statistics.
The JSON includes page counts from the warm-up and wall times from the
measured passes. Every scan must match the independent sorted output and
leave the file unchanged. Results depend on physical page order and range
length. A reduction in fills alone does not establish a speedup.

### Comparing sequential and sparse leaves on Linux

Run the [window trial](bench/window_trial.py) in a fresh folder on the
hosted x64 and ARM64 runners. The companion interpreter test injects a
partial read followed by a failure and checks the one-page retry.

```sh
python3 applications/table_store/bench/window_trial.py outputs/window-trial --leaves 2048 --runs 12 --also-tmpfs > window.json
PYTHONPATH=tests python3 -m unittest test_table_store_interpreter.TableStoreInterpreterTests.test_failed_window_read_retries_only_the_requested_page
```

The trial builds one native release reader with an 8 MiB Crank memory
limit. This limit covers the reader's managed allocations. It is not a
limit on process RSS or the Python fixture generator. Each synthetic leaf
holds 96 rows. Both files have the same size, tree shape and sorted output.
The sequential cursor visits pages 1, 2, 3 and so on. The sparse cursor
visits pages 1, 5, 9 and so on, then 2, 6, 10, continuing until it has
visited every leaf. This layout deliberately removes reuse of prefetched
leaves while retaining the same rows.

Each layout runs through the ordinary cache (no flag), the one-page
window, the four-page window and the automatic window. Before timing,
each mode must skip a
damaged neighbor with `--limit 1` and report its checksum error on a full
scan. Every warm-up and timed scan must preserve the fixture and emit
exactly the expected rows. The ordinary cache must keep standard error
empty. Only the three window modes report page counts. The trial checks
these against the layout. Each grouped sequential fill serves four
leaves. A grouped sparse fill serves one leaf and wastes three pages
(12,288 bytes). Automatic reads must match the four-page fill count
on sequential leaves and the one-page count on sparse leaves, with zero
waste on both full scans. Waste excludes other cache traffic and disk-level effects.

The `crank.table-store.window.v3` report groups results by input location
under `inputs.workspace` and, with `--also-tmpfs`, `inputs.tmpfs`. The latter
repeats the scans on a separate Linux tmpfs at `/dev/shm`. The same binary
writes output to the workspace in both trials. The driver requires matching
fixture and expected output hashes for each layout across filesystems.

Under `cases.sequential` and `cases.sparse`, one warm-up round precedes
the timed rounds. Each pair of rounds reverses reader order. Twelve
rounds place each reader in each position three times. For example,
`comparisons.cache_over_window_auto` divides ordinary cache time by
automatic window time within each round. A ratio above one favors the window.
The report gives all ratios, their median and the number of strict wins.
Times include process startup, row output and any window statistics.
Compare readers within a filesystem and architecture. The workspace
always runs first and both files are warm, so the trial cannot establish
a cold-storage advantage.

### What the hosted trial found

Keep the ordinary cache as the default. The [#601 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/53296082347)
at `a855bd10e` compared both fixed widths with the cache. Four-page reads
beat the cache in 45 of 48 sequential pairs and lost all 48 sparse pairs.
These are median paired speedups over the cache for 12 rounds on each
host and filesystem. The automatic reader was added after this trial.

| Linux host | Input | Sequential, one page | Sequential, four | Sparse, one page | Sparse, four |
| --- | --- | ---: | ---: | ---: | ---: |
| x64 Xeon 6975P-C | workspace | 1.011× | 1.041× | 1.018× | 0.880× |
| x64 Xeon 6975P-C | tmpfs | 1.006× | 1.017× | 1.019× | 0.840× |
| ARM64 part 0xd49 | workspace | 1.018× | 1.107× | 1.017× | 0.919× |
| ARM64 part 0xd49 | tmpfs | 1.024× | 1.081× | 1.019× | 0.892× |

In the [#530 hosted trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53019926969)
at `73a600f63`, the four-page window won all ten sequential pairs and
lost all ten sparse pairs on each host. The table gives median wall times
and the median paired speedup of four pages over the one-page control.

| Linux host | Leaf order | One page (ms) | Four pages (ms) | Paired speedup |
| --- | --- | ---: | ---: | ---: |
| x64 Xeon 6975P-C | Sequential | 8.774 | 8.531 | 1.028× |
| x64 Xeon 6975P-C | Sparse | 8.963 | 10.281 | 0.872× |
| ARM64 part 0xd49 | Sequential | 11.111 | 10.188 | 1.089× |
| ARM64 part 0xd49 | Sparse | 11.048 | 12.380 | 0.894× |

Every scan returned the same 196,608 rows under the 8 MiB limit. Both
hosts passed the damaged-neighbor checks. Sequential grouping reduced
fills from 2,048 to 512 with zero waste. Sparse grouping still required
2,048 fills and left 6,144 fetched pages (24 MiB) unused per scan.
Use `--scan-window 4` only as an experiment on physically adjacent leaves.
The trial compared two explicit window sizes and did not time the ordinary
cache path.

## Tests

```sh
python3 -m unittest tests.test_table_store tests.test_table_store_wasm tests.test_table_store_interpreter tests.test_table_store_stopped
./crank test --backend all --steps 5000000 applications/table_store/checks.crk
```

The interpreter needs the larger number of steps for the tables of the CRC-32.
`tests/test_table_store.py` compares random changes with a dict, and the file with `oracle.py`, a reader of
its own in Python. It cuts and damages the file as a crash between any two syncs could, writes
files with wrong contents and right checksums, runs a file of three times the memory that the
build allows, and repeats a part under the sanitizers of clang.

## Against C

`bench/compare.c` does `batch`, `lookup` and `scan` on the same format, without log, lock, recovery and
checks of what a page contains. Both leave the same bytes. `bench/measure.py` counts user-space
instructions; one run on one laptop, 1,000,000 random keys of 15 bytes:

| Work | `--memory` | Crank `--release` | C `-O2` | Times |
| --- | --- | --- | --- | --- |
| `batch` | 32 | 2,449 M | 2,058 M | 1.19 |
| `batch` | 8 | 3,698 M | 2,859 M | 1.29 |
| `batch` | 1 | 15,270 M | 10,555 M | 1.45 |
| `lookup` of each key | 32 | 2,755 M | 2,159 M | 1.28 |
| `lookup` of each key | 1 | 20,581 M | 16,521 M | 1.25 |
| `scan` | 32 | 384 M | 186 M | 2.06 |

The sort of a batch compares the first 8 bytes of a key as a number. For keys that all begin with the same 8 bytes
a batch takes 1.49 to 1.54 times the instructions of C.

With less memory a batch is merged in more parts, and each writes the pages on its way anew: the
file has 57 MB after the batch with 32 MiB, 958 MB with 1 MiB, and 36 MB after `compact`.

### Comparing full scans on a compacted table

Use a new folder for each run. The optional `--wasm` measurements need
the Wasmtime Python package. Linux hardware counts use `tools/icount.c`.
The report identifies unavailable counters and still gives wall times.

```sh
python3 applications/table_store/bench/measure_scan.py outputs/scan-1m 1000000 \
  --runs 5 --memory 32 --wasm > scan-1m.json
```

The benchmark writes the seeded batch with Crank and compacts it. Every
reader scans that same file. Each run must leave the file unchanged and
write exactly the sorted keys and values generated independently in Python.
The 32 MiB option is for the batch. Both scan implementations use the
same 256 KiB pager budget, rounded up to 17 sets of four 4 KiB frames.

The C command `scan-checked` reads the checkpoint, checks each loaded
page and its cell layout, looks up the table and walks the tree with
an explicit cursor. Like Crank it copies each leaf, checks order between
leaves and flushes complete lines at 64 KiB. It covers this workload only,
with inline values and a final checkpoint. Crank also supports log replay,
range options and values stored on separate pages. The original C `scan`
above does less work. Neither comparison isolates compiler overhead.

A Callgrind run on #374 attributed 44 million instructions to selecting
the next key between the tree and pending changes. With no changes for
the requested table, Crank now scans the checked leaves directly. A table
with pending changes or a drop still uses the merged cursor.

| Native reader | User instructions, millions | Wall ms |
| --- | ---: | ---: |
| Checked C | 219.6 | 81.5 |
| Crank #374 | 349.6 | 88.5 |
| Crank with direct leaf traversal | 295.8 | 86.3 |

| WASI reader | Fuel, millions | Module bytes | Wall ms |
| --- | ---: | ---: | ---: |
| Clang Wasm #374 | 1,091.1 | 598,894 | 357.9 |
| Clang Wasm with direct leaf traversal | 992.5 | 607,262 | 350.2 |
| Direct Wasm #374 | 1,663.4 | 137,301 | 380.1 |
| Direct Wasm with direct leaf traversal | 1,513.6 | 138,575 | 369.3 |

These are local results on Linux x86-64 with Clang 22.1.8, Python 3.14.0
and Wasmtime 51.0.0. The file was 35,528,704 bytes and each output was
28,888,890 bytes. Native times include process startup. WASI times cover
`_start` in a fresh instance, excluding compilation and instantiation.
Times are medians of five interleaved runs after one warm-up per reader.
The two revisions ran separately. Native instruction counts are medians of
five separate runs. Wasmtime fuel measures guest work with a separate
engine and must agree across two runs. Compare fuel only within the same
engine version. The native instruction ratio to checked C fell from
1.59 to 1.35. Both Wasm modules grew by about 1%.
