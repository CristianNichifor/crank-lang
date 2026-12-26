# SQLite store

An optional native command-line store with the same keys, values, and batch format as
[table_store](../table_store/README.md). It uses SQLite for storage and shares portable
Crank command parsing, line reading, and result formatting with table_store.

Build on Linux x86-64 or ARM64 with the SQLite 3 development library installed
(`libsqlite3-dev` on Debian or Ubuntu). The app-local C input manifest requests
`libsqlite3.so.0` and the lock pins its declaration. SQLite 3.45.1 was used for the
tests below.

```sh
./crank build applications/sqlite_store/main.crk --release --target native -o outputs/sqlite_store
outputs/sqlite_store/program shop.db put fruit apple green
outputs/sqlite_store/program shop.db scan fruit --from a --to b
printf 'put\tfruit\tpear\t\n' | outputs/sqlite_store/program shop.db batch
```

| Command | Result |
| --- | --- |
| `get TABLE KEY` | Value followed by a newline |
| `put TABLE KEY VALUE` | Set a value, replacing any previous value |
| `delete TABLE KEY` | Remove a key |
| `drop TABLE` | Remove all keys of a table |
| `tables` | Table names and key counts, separated by a tab |
| `lookup TABLE` | Read keys one per input line and write matching key/value pairs |
| `scan TABLE [--from KEY] [--to KEY] [--limit N]` | Write tab-separated key/value pairs in byte order, from the inclusive lower bound up to the exclusive upper bound |
| `count TABLE [--from KEY] [--to KEY] [--limit N]` | Number of rows the scan would write |
| `batch` | Read tab-separated `put`, `delete`, and `drop` changes and apply them in one transaction |
| `dump` | Write a batch that reproduces the stored data |

A write initializes the file. The filename is relative to the working directory.
SQLite may create a journal beside it. Status 0 indicates success, 1 indicates at least
one missing key in a lookup or a missing key or table in a single get, delete, or drop,
and 2 indicates a failure. Reports go to standard error. A busy database fails immediately.
A batch accepts a final line without a newline. Missing keys or tables in a batch delete
or drop have no effect.

The table_store limits also apply here. Table names are 1 to 64 UTF-8 bytes, keys are 1 to
512 bytes, and neither can contain ASCII control characters. Values may be empty and may
contain up to 1 MiB of bytes other than newline. Use `batch` for a value containing a NUL
byte. It treats all bytes after the third tab as the value. The SQLite database file and
table_store file use different formats. Use `dump` and `batch` to move data between them.

## Native lifetimes

The database owner closes its connection during cleanup. Each prepared statement owns
its SQLite handle and holds a checked reference to its database until finalization. A
failed open closes even a partial handle. Batch and lookup reuse prepared statements.
Reset clears their current bindings, and finalization releases any remaining bindings.
SQLite owns a copy of each bound
BLOB, with its destructor supplied by Crank. The destructor can call `sqlite3_free`
during a synchronous SQLite call on the same thread. This adapter does not register
asynchronous or cross-thread callbacks.

A SQLite row is valid only until an operation on its statement invalidates it. The
adapter copies each returned BLOB into Crank-owned output while the row is current.
No SQLite row view crosses the `unsafe` block. SQLite performs file operations through
its native library, outside Crank's portable file grants. The application opens only
the filename chosen by the user and supplies its own SQL with bound values.

## Verification

```sh
./crank test applications/sqlite_store/portable_checks.crk --backend all
./crank test applications/sqlite_store/checks.crk --backend native --strict-unsafe
python3 -m unittest -v tests.test_sqlite_store
```

The native checks require zero live statements after failed prepares, binds, and writes.
They verify that every database close succeeds and that SQLite's live allocation count
returns to its initialized baseline after each of 24 failed opens and open/failure/close
cycles. The CLI suite compares deterministic batches and queries against both table_store
and a byte-dictionary model. It also checks malformed-input rollback, a SQLite constraint
failure, a busy writer and commit, and exercises binary import and rollback under
AddressSanitizer and UndefinedBehaviorSanitizer.
