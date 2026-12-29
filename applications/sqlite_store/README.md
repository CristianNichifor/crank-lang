# SQLite store

An optional native command-line store with the same keys, values, and batch format as
[table_store](../table_store/README.md). It uses SQLite for storage and shares portable
Crank command parsing, line reading, and result formatting with table_store.

Build on Linux or macOS on x86-64 or ARM64, or on Windows x64.
Linux needs SQLite development files (`libsqlite3-dev` on Debian or Ubuntu). On macOS use Clang with the
active SDK, which supplies the SQLite link stub. The project pins the
[SQLite wrapper and its C input manifest](../../libraries/sqlite/README.md).
Use these commands on Linux and macOS.

```sh
./crank build applications/sqlite_store/main.crk --release --target native -o outputs/sqlite_store
outputs/sqlite_store/program shop.db put fruit apple green
outputs/sqlite_store/program shop.db scan fruit --from a --to b
printf 'put\tfruit\tpear\t\n' | outputs/sqlite_store/program shop.db batch
printf 'apple,"red, green"\npear,ripe\n' | outputs/sqlite_store/program shop.db import-csv fruit
outputs/sqlite_store/program shop.db export-csv fruit > fruit.csv
outputs/sqlite_store/program shop.db check
```

On Windows use Clang in a Visual Studio x64 Developer Command Prompt with
the Windows SDK and `dumpbin`. The system supplies `winsqlite3.dll`. The database
argument uses the same relative path syntax on all hosts. Use `/` between
components, for example `data/shop.db` in an existing `data` directory.

```bat
python crank build applications/sqlite_store/main.crk --release --target native -o outputs/sqlite_store
outputs\sqlite_store\program.exe shop.db put fruit apple green
outputs\sqlite_store\program.exe shop.db scan fruit --from a --to b
outputs\sqlite_store\program.exe shop.db check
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
| `import-csv TABLE` | Read headerless key,value records from standard input in one transaction |
| `export-csv TABLE [--from KEY] [--to KEY] [--limit N]` | Write headerless key,value records to standard output in key byte order |
| `dump` | Write a batch that reproduces the stored data |
| `check` | Check an existing store and print `ok` on success |

A successful batch initializes its schema and commits its changes together. A single write also initializes the file.
The filename is relative to the working directory.
SQLite may create a journal beside it. Status 0 indicates success, 1 indicates at least
one missing key in a lookup or a missing key or table in a single get, delete, or drop,
and 2 indicates a failure. Reports go to standard error. A busy database fails immediately.
A batch accepts a final line without a newline. Rejected input reports its line number and rolls back the batch.
Missing keys or tables in a batch delete or drop have no effect.

The table_store limits also apply here. Table names are 1 to 64 UTF-8 bytes, keys are 1 to
512 bytes, and neither can contain ASCII control characters. Values may be empty and may
contain up to 1 MiB of bytes other than newline. Use `batch` for a value containing a NUL
byte. It treats all bytes after the third tab as the value. The SQLite database file and
table_store file use different formats. Use `dump` and `batch` to move data between them.

Before writing each `dump` row, the store checks the table, key and value
against the batch limits. If another SQLite client wrote an invalid field,
`dump` reports the field and exits with status 2. Earlier rows may already
have reached standard output. Save the dump to a file and check the exit
status before replaying it. On failure discard the partial output, correct
the source data and run `dump` again.

## Importing and exporting CSV

Use `sqlite_store FILE import-csv TABLE` for exactly two fields per record.
The first field is the key and the second is the value. The first record
is data. Quote fields containing commas and double each embedded quote.
The same key and value limits apply after decoding. An empty value is valid.

CSV input errors identify the record and field, counting from 1. A quoted
newline stays in its record. A missing value field points to field 2 and
an extra comma after the value points to field 3. Quoting errors and a
missing LF after a record CR identify the field being read. For example,
an open quote in the second value at EOF reports
`record 2, field 2: unterminated quoted CSV field`.

Each record updates just its key in the selected table. The last occurrence
of a repeated key wins. The command streams input through one prepared
statement and commits only after reaching EOF. Empty input succeeds.
Malformed input, a read failure or a SQLite error rolls back all changes,
including creation of the schema. A new database file can remain on disk.
Success produces no output. Failure writes a diagnostic to standard error
and exits with status 2.

Use `sqlite_store FILE export-csv TABLE` to read one table from an existing
store in the same key order as `dump`. Use the same bounds as `scan`.
For example, `export-csv fruit --from apple --to pear --limit 10` writes
at most ten records starting at `apple` and stopping before `pear`.
A missing table, an empty range or `--limit 0` produces empty output and
succeeds.

Records end with CRLF. Fields containing commas, double quotes
or carriage returns are quoted, with each embedded quote doubled. Other
bytes, including NUL, pass through unchanged. Either store can read the
result with `import-csv`.

Export opens the database read-only and streams the rows. A database or
write failure returns status 2 and can leave partial output. Check the
exit status before importing the file.

## Checking a store

Run `sqlite_store FILE check` with no further arguments. It opens the file
read-only and checks one snapshot. It first runs SQLite’s integrity check,
then verifies the layout of `main.entries` and reads each row against the
same table, key and value rules as `put`. The table must be `STRICT` and
`WITHOUT ROWID` with exactly three `BLOB NOT NULL` columns in order
(`name`, `key`, `value`) and primary key `(name, key)`.

Success writes one line, `ok`, and exits with status 0. A missing file,
missing schema, invalid row or lock that blocks reading produces a
diagnostic on standard error and status 2. The command never initializes
or repairs the store. Read-only access concerns the database contents.
SQLite manages any journal and shared-memory files beside it.

## Native lifetimes

The [shared wrapper](../../libraries/sqlite/README.md#ownership) describes connection and statement
ownership, bound values, copied row bytes, and the cleanup callback. Batch and lookup reuse prepared
statements. SQLite performs file operations through its native library. The application opens the filename
chosen by the user and supplies its own SQL with bound values.

## Verification

```sh
./crank test applications/sqlite_store/portable_checks.crk --backend all
./crank test applications/sqlite_store/checks.crk --backend native --strict-unsafe
python3 -m unittest -v tests.test_sqlite_store
```

A failed insert can leave a statement available for another operation.
The [reset check](checks.crk) replaces a bound blob, tries a duplicate
key and gets the same constraint error from both step and reset. The
wrapper clears the bindings before reporting the reset error. The next
insert on the same statement stores NULL, then binding an empty value
stores a distinct zero-length blob. The [Windows SDK probe](../../tests/support/winsqlite3-probe.c)
counts one release for each copy at replacement, clear and finalization.
The compiler rejects returning a statement that borrows a local database
with E713.

The native checks require zero live statements after failed prepares, binds, and writes.
A failed CSV upsert prepare must leave the same connection ready for a new write
transaction. If a trigger rolls back an import, the CLI must preserve the constraint
error, leave the original rows intact and accept a corrected import on retry.
The checks verify that every database close succeeds and that SQLite's live allocation count
returns to its initialized baseline after each of 24 failed opens and open/failure/close
cycles. The CLI suite compares deterministic batches and queries against both table_store
and a byte-dictionary model. It also checks malformed-input rollback, a SQLite constraint
failure, a busy writer and a busy commit. On Linux and macOS it also exercises
binary import and rollback under AddressSanitizer and UndefinedBehaviorSanitizer.
