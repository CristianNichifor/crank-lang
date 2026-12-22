# Cooperative writer locks

Use `core:file_lock` when every writer agrees on a dedicated marker path.
For example, writers to `store` can reserve `store.lock`. Readers can still
open the store. A writer that ignores this convention can change the store.

```crk test
import "core:file_lock"
import "core:dir"
import "core:fs"
import "core:host"
import "core:path"

fn update(folder: ref host.DirectoryAccess, marker: ref path.Path,
          target: ref path.Path, bytes: []u8) -> fs.Error!void {
    try file_lock.acquire(folder, marker)
    defer file_lock.discard(folder, marker)
    try dir.replace_file(folder, target, bytes)
}

fn denied() -> fs.Error!void { fail fs.Error.NoWriteRight }

test "writing requires a writable directory" (system: host.Host) {
    mut heap = system_allocator()
    let marker = try path.parse(mut heap, "store.lock")
    let target = try path.parse(mut heap, "store")
    let reader = try dir.read_only(system.files)
    defer dir.discard(move reader)
    assert(update(reader, marker, target, "data") == denied())
}
```

Acquisition tries `dir.create_new` once and closes the empty file. Its
directory entry holds the lock. `fs.Error.AlreadyExists` means the path
was occupied. Leave it untouched and report contention or retry within
a caller-defined limit. Other filesystem errors propagate.

Only the successful writer may remove the marker, exactly once. Keep its
path and parent directories stable. The library cannot verify ownership.
Deferred `discard` attempts removal on ordinary and typed error exits and
ignores deletion failures. To observe those failures, save the write
result, call `try file_lock.release(folder, marker)` and then propagate
the saved result. Omit the defer in that case. A second deletion could
remove another writer's lock.

Traps, process interruption and failed deletion can leave a stale marker.
Stop all writers, check the data for interrupted changes and remove the
marker before restarting. Age alone cannot prove a writer has stopped.

The package needs `files` and a writable directory grant covering the marker.
Read-only access fails with `NoWriteRight`. The interpreter, native and
both Wasm engines use the existing [directory operations](../../SPEC.md).
A host without the required directory operations reports `Unavailable`.
Use a filesystem that supports atomic exclusive creation.
