# File writeback and data-only sync

An exporter can ask the host to start writing a completed range while
it prepares the next one. Use `fs.writeback` for that hint. Use
`fs.sync_data` when progress must wait for file data and the metadata
needed to retrieve it. Both calls borrow a writable `FileAccess` and
leave the file position alone.

| Call | Meaning of `true` | What remains to do |
| --- | --- | --- |
| `fs.writeback(mut file, offset, length)` | The host accepted a request to start writeback. | Completion and ordering remain unknown. The host can round the range to pages or block during submission. |
| `fs.sync_data(mut file)` | The host completed a data barrier for the whole file, including metadata such as length needed to read the bytes back. | Use `fs.sync` for full file metadata and `dir.sync` for directory changes. |

Both return `fs.Error!bool`. A `false` result means the operation is
unsupported and no substitute barrier was requested. Skip an optional
hint in that case. If the caller requires a data barrier, explicitly
fall back to `fs.sync` or reject the operation. Propagate actual errors.

## Write a new file

This example submits the first range, writes the tail and waits on the
full file. It checks close and the parent directory before reporting
success. A failed operation can leave a partial file. Use
`dir.replace_file` for an atomic replacement subject to the directory
sync limits in [the specification](../../SPEC.md).

```crk test no-run
import "core:dir"
import "core:fs"
import "core:host"
import "core:path"

error Failure { include fs.Error, include path.Error }

fn export_rows(file: mut host.FileAccess) -> fs.Error!void {
    try fs.write(mut file, "head")
    let started = try fs.writeback(mut file, 0, 4)
    if !started { print("writeback unavailable") }
    try fs.write(mut file, "tail")
    try fs.sync(mut file)
}

fn main(system: host.Host) -> Failure!void {
    mut heap = system_allocator()
    let name = try path.parse(mut heap, "export.bin")
    mut file = try dir.create_new(system.files, name)
    export_rows(mut file) catch |why| {
        fs.discard(move file)
        fail why
    }
    try fs.close(move file)
    try dir.sync(system.files)
}
```

If intermediate checkpoints also require data durability, call this
helper at each checkpoint. Keep the final file and directory barriers.

```crk test no-run
import "core:fs"
import "core:host"

fn checkpoint(file: mut host.FileAccess) -> fs.Error!void {
    let complete = try fs.sync_data(mut file)
    if !complete { try fs.sync(mut file) }
}
```

## Validation and support

The write right is checked first, even for an invalid range. A read-only
handle fails with `fs.Error.NoWriteRight`. The two unsigned 64-bit byte
arguments describe the half-open interval starting at `offset` and ending
before `offset + length`. The length must be positive and the end at most
9,223,372,036,854,775,807. Invalid ranges fail with `fs.Error.SyncFailed`
before host dispatch, including on unsupported platforms.

Linux native builds and the Linux interpreter request
`sync_file_range` with only `SYNC_FILE_RANGE_WRITE` for writeback and
`fdatasync` for data sync. Interrupted operations retry. A missing
provider or an unsupported request (`ENOSYS`, `EOPNOTSUPP` or `EINVAL`)
returns `false`. Other failures, including I/O errors, report
`fs.Error.SyncFailed`. Non-Linux hosts, hosted Wasm and WASI currently
return `false` for both operations after validation. The separate
`dir.sync` operation reports `fs.Error.SyncUnsupported` when the parent
directory cannot be synced. A caller requiring durable publication
must handle that result as a failure.
