# Inspect an open file

Use `fs.metadata` to record a file's size and modification time. If only
the time matters, call `fs.modified_ns`. Both borrow the same open handle
even if another process replaces the original path.

```crk test no-run
import "core:dir"
import "core:fs"
import "core:host"
import "core:path"

error Failure { include fs.Error, include path.Error }

fn main(system: host.Host) -> Failure!void {
    mut heap = system_allocator()
    let name = try path.parse(mut heap, "records.bin")
    let file = try dir.open_read(system.files, name)
    defer fs.discard(move file)
    let info = try fs.metadata(ref file)
    print(info.size, info.modified_ns)
}
```

The example requires a readable regular file named `records.bin` beneath
the granted working directory. Both queries carry the `files` effect.
They need no clock grant, additional path lookup or guest allocation.
They preserve the cursor and the handle's existing rights. A write-only
handle also works where its provider permits metadata queries.

The timestamp counts signed nanoseconds since 1970-01-01 UTC. Filesystem
resolution varies. A writer can make two changes within one tick, or change
the file between the timestamp query and the size query. Use independent
synchronization if the observations need to agree.

## Errors and host limits

A nonregular file, absent timestamp provider or out-of-range timestamp
returns `fs.Error.Unavailable`. Permission denial returns
`fs.Error.PermissionDenied`. Other timestamp failures return
`fs.Error.ReadFailed`. A subsequent size query can return `fs.Error.SizeFailed`.

The interpreter, native C and hosted Wasm support signed times. On Windows,
Node's ordinary descriptor adapter refuses ambiguous dates from 2³¹ to
just below 2³² seconds since the epoch. The Windows directory addon uses
the held Windows handle directly. Both Wasm backends under WASI preview 1
accept only unsigned times through the signed maximum. Some providers
clamp pre-epoch values to zero. See the [adapter notes](../design/open-file-timestamps.md).
Freestanding builds cannot query host files.
