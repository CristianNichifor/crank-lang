# Strict file replacement

Use `dir.replace_file_strict` when you must confirm both the file contents
and the name before acknowledging an update. The caller needs a writable
directory and a parsed path. The destination must be absent or a regular
file. The same permission and temporary-file rules apply as for
[`dir.replace_file`](../../SPEC.md#errors-capabilities-and-allocation).

The call returns `dir.ReplaceError!void`. For example, a caller can give
each outcome a different exit status.

```crk test
import "core:dir"
import "core:fs"
import "core:host"
import "core:path"

fn install(folder: ref host.DirectoryAccess, at: ref path.Path, bytes: []u8) -> i32 {
    dir.replace_file_strict(folder, at, bytes) catch |why| {
        match why {
            dir.ReplaceError.BeforeRename { cause } {
                if cause == fs.Error.SyncUnsupported { return 3 }
                return 1
            }
            dir.ReplaceError.Visible { cause: _ } { return 2 }
        }
    }
    return 0
}

test "a read-only grant fails before rename" (system: host.Host) {
    mut heap = system_allocator()
    let at = try path.parse(mut heap, "state")
    let reader = try dir.read_only(system.files)
    defer dir.discard(move reader)
    assert_equal(install(reader, at, "new"), 1)
}
```

| Outcome | What the caller knows |
| --- | --- |
| Success | The host confirmed the file sync, close, rename and final parent directory sync. |
| `BeforeRename { cause }` | This attempt did not publish. The destination is unchanged by this call. |
| `Visible { cause }` | The rename succeeded but the final parent sync failed. The new contents were published and may be lost after a crash. |

Both failures carry the original `fs.Error`. A strict call holds one
parent directory throughout. It syncs the parent before creating the
temporary file to check support, syncs the file after writing all bytes,
then syncs the parent again after the rename. No extra caller sync is
needed. The first directory sync cannot guarantee the last will succeed.

## Retry after publication

Keep exclusive writer access and the parent path stable across attempts.
After `Visible`, retry with the **same path and bytes**. Each call writes
a fresh temporary file and repeats all barriers, even if a read would
already return the requested bytes. Acknowledge only success. A later
`BeforeRename` describes that attempt alone and leaves any earlier
uncertain publication unresolved. If another writer could have intervened,
check which revision should win before retrying.

## Host support

The interpreter, native POSIX hosts and hosted Wasm can succeed where the
host and filesystem provide directory handles, atomic rename and working
file and directory syncs. Windows hosts and Wasmtime under WASI report
`SyncUnsupported` for directory sync. Missing directory operations or
grants can fail earlier. Durability relies on the host honoring its syncs.
The regular `dir.replace_file` skips the preflight and tolerates
`SyncUnsupported` from its final directory sync.
