# Watch a granted directory

Use `core:watch` when a caller can choose when to poll. Start with
`dir.entries`, do other work, then call `watch.poll` on the same directory.
Keep the returned listing as the baseline for the next poll.

```crk test no-run
import "base:mem"
import "core:dir"
import "core:host"
import "core:watch"

error Failure { include mem.ArenaError, include watch.Error }

fn main(system: host.Host) -> Failure!void {
    mut heap = system_allocator()
    mut first = try arena(mut heap, 4096)
    mut second = try arena(mut heap, 4096)
    let before = try dir.entries(system.files, mut first)
    // Poll at the next application tick.
    mut changes = 0
    let after = try watch.poll(system.files, mut second, before, fn [mut changes](change, name) {
        changes += 1
        return true
    })
    print(changes, dir.count(after))
}
```

Each call lists one directory including hidden names. The callback receives
`Added`, `Removed` or `KindChanged` and the raw name in ascending byte order.
A rename to an unused name produces a removal and an addition in that order
only if the old name sorts first. Links are listed without following them.
The callback borrows the name for that call. Returning false stops delivery
with `WatchCancelled`. The previous listing remains usable. Retrying may repeat
events already delivered. Cancellation cannot interrupt a host call.

Budget space for two listings, including names, kinds, offsets and any
retries during directory growth. Release each arena after its listing's
last use, including a failed poll's scratch arena. A full arena reports
`ReadTooLarge` before delivery starts. The host can still scan the whole
directory. Polling observes successive states and can miss transient
changes. A scan concurrent with writes can reflect different instants.

For same-kind file replacements or edits, call
`watch.file(root, at, before, mut scratch)` with a parsed path and the
previous bytes. On success, `changed` indicates a byte difference and
`scratch[0..used]` is the next sample. Alternate two arrays to keep the
previous bytes until success. A full array requires a one-byte EOF probe.
An oversized file reports `ReadTooLarge`, a missing file reports `NotFound`,
and every exit after opening discards the handle. Metadata-only changes
are invisible.

Both operations borrow a readable directory grant. They work with
`dir.read_only` and require no clock, worker or unrestricted path grant.
They inherit the host support and errors of `dir.entries` and
`dir.open_read`, including `Unavailable` for missing host support.
See the [four-backend fixture](../../tests/fixtures/host-watch.crk).
