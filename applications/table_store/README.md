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
`batch` command.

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
| `dump` | everything, as the input of a `batch` that makes it again |
| `compact` | writes the file anew without what was replaced |
| `check` | reads every page in use, and verifies checksums, order, bounds and counts |

A line of a batch is `put`, `delete` or `drop`, the table, the key and the value, with a tab
between them. The value is all that follows the third tab.

The status is 0 when all went well, 1 when a key or a table is not there, and 2 when the
program stopped; standard error says why.

| Limit | |
| --- | --- |
| name of a table | 1 to 64 bytes of UTF-8 without control characters |
| key | 1 to 512 bytes without control characters |
| value | 1 MiB, without a line end |
| `--memory` | 1 to 32 MiB, for pages and for the changes of a batch that wait |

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
  `compact` writes it anew. A `compact` that fails deletes it, and `FILE` stays as it was.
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

A file is untrusted. Each page is verified when it is read, and a broken one ends in a message.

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
