# SQLite

This Crank library wraps the system SQLite 3 C API for native Linux and macOS on x86-64 and ARM64, and Windows on x64.
[SQLite store](../../applications/sqlite_store/README.md) and the
[doc-site index](../../applications/doc_site/README.md#persistent-page-index) use it as an optional named collection.

Projects admit the `sqlite` collection with `allow-c` and `allow-unsafe`, permit `extern` and `unsafe`, and pin
`api.crk` and `c-inputs.toml` with `crank lock`. The manifest declares SQLite 3.45. Both applications use the same
locked wrapper on all three platforms. The build checks the library name in the manifest.
The declared version is package metadata. The store uses SQLite strict tables.

| Native host | Build prerequisite | File hashed in the build receipt | Runtime library |
| --- | --- | --- | --- |
| Linux | SQLite development files, e.g. `libsqlite3-dev` on Debian and Ubuntu | Shared object selected through `libsqlite3.so` | `libsqlite3.so.0` |
| macOS | Active macOS SDK and Clang | SDK stub `usr/lib/libsqlite3.tbd` | `/usr/lib/libsqlite3.dylib` |
| Windows x64 | Visual Studio developer shell and Windows SDK | SDK import library `Lib/<version>/um/x64/winsqlite3.lib` | `winsqlite3.dll` |

On Windows use a Visual Studio x64 developer shell with Clang, LLD and
`dumpbin` on `PATH`. The build reads the absolute `WindowsSdkDir` and
the four-part `WindowsSDKVersion` selected by that shell. It checks the
import library for x64 imports from `winsqlite3.dll`. The installed DLL
can change independently of the SDK. A build receipt identifies only
the import library. Use a Windows runtime with the required SQLite APIs
and strict table support.

On macOS select the SDK with `SDKROOT` or let Crank query `xcrun`. If a build reports
E824, check the selected SDK for the stub and the expected install name. The system
provides the library at runtime. See [C inputs of a library](../../SPEC.md#c-inputs-of-a-library).

## Ownership

| Call | Lifetime |
| --- | --- |
| `open(mut space, path, writable)` | The returned `Database` owns a connection. Scope cleanup closes it. A writable connection can create the file. `space` allocates the temporary C filename. SQLite interprets special filenames such as `:memory:`. |
| `prepare(ref db, sql)` | The returned `Statement` owns the first prepared statement in `sql` and borrows `db` for its lifetime. Scope cleanup finalizes it. The database must outlive the statement. |
| `bind_blob(mut stmt, index, data)` | SQLite takes a copy, including for a zero-byte value, and releases it on clear, replacement or finalization. The caller retains its original buffer. |
| `step(mut stmt)` | `true` makes a row available, and `false` marks completion. Step errors propagate. |
| `column_blob(stmt, index, mut out)` | Appends a copy from the active row to the caller's buffer. The buffer can outlive the statement and database. |
| `column_int(stmt, index)` | Copies an integer from the active row. |
| `reset(mut stmt)` | Rewinds the statement and clears its bound inputs. |
| `execute(ref db, sql)` | Runs a statement that completes without returning rows. |
| `in_transaction(ref db)` | Reports whether the connection is in a transaction. The caller decides when to commit or roll back. |

Bind indices are one-based and result column indices are zero-based. Statement values carry a reference to their
database. Scope them so each mutable statement use completes before another statement sharing that database is
mutated. SQLite owns raw row memory, which can expire on step, reset or finalization. The wrapper keeps that
memory inside the FFI call and returns plain data or copies into Crank-owned storage.

The bound byte copy is allocated with SQLite and released by a synchronous C callback. The callback carries no
Crank closure state or borrowed user storage. The library keeps connection and statement ownership on the Crank
side of the module API.
