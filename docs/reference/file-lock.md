# Cooperative writer locks

Writers using `core:file_lock` agree on one protocol and a dedicated path
beneath a writable directory. Readers can still open the data. A writer
that ignores the convention can change it.

| Choose | Contention | Release | After process death |
| --- | --- | --- | --- |
| [Kernel lock](#kernel-lock) on a supported local filesystem | `file_lock.Error.LockBusy` | Consume a `Lock` | The kernel releases the lock on final close. The file stays. |
| [Marker](#marker) with exclusive file creation | `fs.Error.AlreadyExists` | Delete the marker | A stale marker can require manual recovery. |

Use different names for different protocols. Stop all writers before a
migration and check for interrupted updates. A marker owner can delete
a kernel lock file, allowing later writers to lock a different object.

## Kernel lock

For a store replaced by rename, choose a stable sibling such as
`store.writer`. Keep that file and its parent directories in place across
updates. Never unlink the lock file during cleanup or recovery. A process
that acquires the lock after a crash must still check the data for an
interrupted update. Locking provides no durability barrier.

```crk test no-run
import "core:dir"
import "core:file_lock"
import "core:host"
import "core:path"

fn update(folder: ref host.DirectoryAccess, guard: ref path.Path,
          target: ref path.Path, bytes: []u8) -> file_lock.Error!void {
    let held = try file_lock.try_lock(folder, guard)
    defer file_lock.discard_lock(move held)
    try dir.replace_file(folder, target, bytes)
}
```

`try_lock` opens or creates a regular file without truncation and requests
one exclusive advisory lock. It never waits for another holder to leave.
File lookup and opening can still take time. A separate open by the same
process also contends. Retry `LockBusy` under a caller-defined limit.
`LockUnsupported` means the host or provider lacks this lock operation.
Choose how to handle that explicitly. Falling back to a marker while other
writers use kernel locks can admit two writers.

The returned `file_lock.Lock` owns the open handle. Move it exactly once,
including on an early return or typed error. The defer above ignores close
errors. To observe them, omit the defer, save the write result, call
`try file_lock.unlock(move held)` and then propagate the saved result.
Even a failed close consumes the handle. Never retry close.

The package needs `files` and a writable directory grant. A read-only
directory gives `NoWriteRight` before path lookup. The regular directory
path rules apply, including refusal of symbolic links. Use a
local filesystem with compatible `flock` semantics on Linux or macOS with
the interpreter or native backend. Windows and both Wasm backends report
`LockUnsupported` on a writable grant. Descriptors close on exec. A
descriptor duplicated or inherited outside Crank can keep the lock alive
until its last reference closes. See [lock lifetime and recovery](../design/open-file-locks.md).

## Marker

For example, writers to `store` can reserve `store.lock`.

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
