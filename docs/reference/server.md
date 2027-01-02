# A server: thousands of clients in one loop

`core:server` manages connections on one thread. The launcher binds and
listens. The program takes clients from the open listener and sets their
deadlines. The server allocates its connection table once at startup.

Native Linux uses `epoll`. The [native macOS trial](../design/macos-server-decision.md)
uses `kqueue` with the same API and launcher flags. The [loopback trials](../design/macos-server-decision.md#capacity-follow-up)
reached 10,000 occupied slots on Linux and macOS. The [Windows trial](#windows-trial)
allows up to 512 places with explicit opt-in. The [HTTP service](../../applications/http_service/README.md)
uses the Linux server. For up to eight clients, [core:listener](listener.md)
is simpler.

On Linux you can request a table of up to 1,000,000 places. Each open
connection needs a file descriptor, kernel socket memory and application
state. Use the [staged loopback trial](../guides/ci.md#large-linux-connection-trial)
to check how many places a particular runner can occupy. A per-address
limit below the table size currently requires a linear scan on admission.
The trial uses a table-wide limit and an echo fixture with small fixed
buffers. The HTTP example has different costs.

The [hosted quota experiment](../guides/ci.md#compare-per-address-http-admission)
builds a separate runtime with an address index. Ordinary programs keep
the scan. For a lower address limit the experiment adds
`16 × ceil(3 × places / 2)` bytes to the caller's table. At one million
places the table then occupies 56,004,160 bytes before the separate
deadline and slot buffers. A table-wide limit adds zero bytes.
Each bucket holds the IPv4 address or leading 64 IPv6 bits and a live
count. The index uses linear probing and closes gaps on final removal.
Collisions can still require linear work. New peers consume a count only
after the OS accept and range checks succeed. A dropped peer releases
its count before its place can be reused or retired.

At 8,192 places, the [address index trial](../guides/ci.md#address-index-results-on-linux)
finished filling and verifying connections sooner in two of four pairs
and used 214 KiB more RSS at the median. The index remains experimental.
[HTTP trials on two Linux hosts](../guides/ci.md#http-timer-results-at-100000-connections)
verified 100,000 open sockets with up to 1,024 active readers. All 71
missed sends were final ticks where the driver resumed after the window
closed. No outstanding exchange cost a tick in these runs. The service's
maximum sustained rate remains unknown.

Save the example below as `echo.crk` and start it on loopback.

```sh
./crank-stream --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 --max-connections 16 \
    --clock echo.crk
```

## Windows trial

Save the same example as `echo.crk`. From PowerShell in the checkout, run

```powershell
python .\crank-stream --experimental-windows-server --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 --max-connections 16 --clock echo.crk
```

The native Windows launcher passes the listening socket and a stop event
to the child. The child uses `WSAPoll` to scan watched sockets on one
thread. The 512-place cap applies on all Windows versions. There is no
`ProcessSocketNotifications` backend or shared-port worker pool. The
range, quota and clock requirements below still apply. The experiment
leaves `core:listener` unchanged.

To measure turnover, manually dispatch [Windows server churn](../../.github/workflows/server-windows-churn.yml).
The defaults match #538. One hosted Windows runner starts one echo
process. A loopback driver fills all 512 places serially, checks a second
echo on every open connection, half-closes each one and requires EOF.
Sixteen rounds require 8,192 connections, 16,384 exact replies and a
clean exit on the stop event. The 7,680 reuses follow from refilling the
same bounded table after each drain. The driver does not inspect slot IDs.

For a longer comparison choose 24 rounds and two or three repeats. Run
once with `arrivals` set to 1, then repeat with 8 or 32. In parallel mode
client threads wait at a barrier before connecting. Each group finishes
its first echoes before the next group starts. Full-table echoes stay
serial in all modes. Each repeat gets a fresh runner in sequence.
A 24-round repeat uses 12,288 connections.

Each repeat saves `windows-churn.json` with completed rounds, including
partial results on failure. Check `passed` first. Refill trials report
per-round p50, p95, p99 and maximum times in microseconds. The driver measures client socket
setup, first echo after connect, the combined interval for each client,
and echo at full occupancy. These include client scheduling and exclude
the barrier wait. The first round can include server startup delay.

Full and drained samples give the server process working set, its running
peak, private committed bytes (`PrivateUsage`) and process handle count. They exclude the Python
driver and kernel socket buffers. A process can commit memory without all
of it being resident. Private commit includes memory the allocator keeps
for reuse, so growth alone cannot establish a leak.

For equal durations set `round_seconds` to 15 for both 1 and 32 arrivals.
The default of 0 keeps the original unpaced run. With pacing, after
checking EOF and sampling drained memory the driver waits until the next
15-second boundary from the start of the trial. It samples memory again
at that boundary, including the last one. This gives 24 rounds in six
minutes. For 16 and 24 rounds idle times can differ. Only `trial_elapsed_ms`
includes these waits in the trial duration. Latencies and each round's
`elapsed_ms` exclude them. A round that runs over budget or a boundary
sample more than 250 ms off schedule fails the comparison.

Compare the first and last quarter medians for the working set and private
commit in `boundary_quarter_medians_bytes` and
`boundary_private_quarter_medians_bytes`. The corresponding `drained_`
fields measure memory immediately after closing connections in both modes.
Changes are last minus first. Inspect the individual rounds before inferring
a trend.

For a longer comparison choose 48 rounds, `round_seconds` 15 and
`arrivals` 1, then repeat with 32. Each runner opens 24,576 connections
over 12 minutes, still at most 512 at a time. After both echoes the
driver holds the sockets until second 12 of each round, samples the
full table and begins draining. This hold contributes to `elapsed_ms`
but stays outside the latency samples. The comparison fails if drain
starts more than 250 ms late or the measured idle interval after drain
differs from three seconds by more than 250 ms. Time spent with a full
table can still vary between modes.

To compare connection lifetimes, set `round_seconds` to 28 with 48 rounds
and run once each with 1 and 32 arrivals. The driver spaces batches evenly
from second 0 through second 12. It checks both echoes and half-closes
each client 13 seconds after its own connect completes, in completion
order. It still requires EOF on every socket and three seconds of drained
idle time. This schedules 24,576 connections over 22 minutes 24 seconds.

`lifetime_us` measures client connect completion through write shutdown.
`full_overlap_ms` measures the interval from the last connection to the
first half-close. These are client timings. The server may accept a socket
later and observe EOF later. Check `max_connect_lag_ms` for the largest
gap between scheduled arrival and completed connect, including setup.
The run fails if this gap or any client's lifetime error exceeds 250 ms.
Pacing waits contribute to `elapsed_ms` and stay outside echo latencies.

Each 48-round run records `before_traffic` after 15 quiet seconds, then
`boundary_six_round_medians` for eight consecutive blocks and `idle_tail`
every 15 seconds for one minute after the last round. Compare the first
block with the baseline, check the later blocks for continued growth
or a plateau, then check whether private commit or handle counts fall
during the idle minute. The baseline and tail are outside `trial_elapsed_ms`.

[Windows Server 2025 run 53048000560](https://github.com/CristianNichifor/crank-lang/actions/runs/53048000560)
at `44f0614b` passed all 16 rounds and shut down cleanly in 32.2 ms.
Across rounds, p99 latency ranged from 21.25 to 21.67 ms for connect
through first echo and from 208 to 327 µs for an echo at full occupancy.
The server working set peaked at 5.59 MiB. Its drained size grew from
5,028 to 5,588 KiB between the first and last rounds.

At `ac2594a6`, both [serial repeats](https://github.com/CristianNichifor/crank-lang/actions/runs/53052475427)
and both [32-client repeats](https://github.com/CristianNichifor/crank-lang/actions/runs/53052498908)
passed all 24 rounds each. Each server handled 12,288 connections,
returned 24,576 exact replies and exited cleanly in 24–33 ms.
Latency cells show the median of 24 per-round p99s, in milliseconds.
Time sums the rounds. Memory change compares the drained quarter medians.

| Arrivals | Repeat | Time (s) | Setup | First echo | Full table | Peak (MiB) | Change (KiB) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 181.8 | 21.55 | 0.36 | 0.29 | 5.72 | +470 |
| 1 | 2 | 163.6 | 21.35 | 0.41 | 0.35 | 5.64 | +246 |
| 32 | 1 | 11.0 | 26.52 | 3.42 | 0.28 | 5.19 | +22 |
| 32 | 2 | 8.8 | 14.89 | 1.87 | 0.20 | 5.15 | +18 |

Client setup took the most time in both modes. Parallel arrivals raised
first-echo latency on these runners. Client scheduling and server work
both contribute. Drained memory rose each quarter in both serial repeats.
The parallel runs also finished much sooner.

At `c24de391`, the [paced serial repeats](https://github.com/CristianNichifor/crank-lang/actions/runs/53060809513)
and [paced 32-client repeats](https://github.com/CristianNichifor/crank-lang/actions/runs/53060816458)
each ran for six minutes. All four passed 24 rounds with 12,288 connections,
24,576 exact replies and clean shutdown per repeat. All 96 samples fell
within 1 ms of their 15-second boundaries. Latencies below use the same
median of round p99s in milliseconds. Changes in KiB compare first and
last quarter medians at the scheduled boundaries.

| Arrivals | Repeat | Setup | First echo | Full table | Working set change | Private commit change |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 21.04 | 0.36 | 0.25 | +410 | +388 |
| 1 | 2 | 21.51 | 0.43 | 0.34 | +484 | +464 |
| 32 | 1 | 27.61 | 4.47 | 0.33 | +88 | +66 |
| 32 | 2 | 28.58 | 5.51 | 0.33 | +130 | +68 |

Serial private commit rose every quarter in both repeats. Equal elapsed
time left a substantial difference in memory growth. Parallel clients
still spent longer idle after each drain, and each repeat used a different
runner. These samples cannot distinguish allocator retention from live
allocations or establish a leak.

At `bbf22b82` the [serial trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53120625426)
and [32-client trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53120633542)
each completed 48 rounds in 12 minutes with 24,576 connections, 49,152
exact replies and clean shutdown. Idle time after drain ranged from
2.972 to 2.985 seconds. Both servers held 580 handles at full occupancy
and returned to the baseline of 68 after every drain.

| Arrivals | Private commit before traffic (KiB) | Six-round boundary medians (KiB) | After idle minute (KiB) |
| ---: | ---: | --- | ---: |
| 1 | 944 | 1,468 → 1,652 → 1,666 → 1,718 → 1,872 → 1,882 → 1,962 → 2,036 | 2,036 |
| 32 | 948 | 1,150 → 1,188 → 1,164 → 1,204 → 1,196 → 1,176 → 1,220 → 1,200 | 1,220 |

Serial private commit continued rising through the final block. In both
trials it stayed at the last boundary reading throughout the idle minute.
Each mode ran once on a separate runner. Median time holding the full
table after both echoes differed (6.81 versus 11.64 seconds). The results
leave the cause of the growth open.

At `d86b4af7` the [serial trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53247757345)
and [32-client trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53250267527)
matched client lifetimes. Both passed 48 rounds of 512 clients, verified
49,152 replies each and shut down cleanly. The largest deviation from
13 seconds was 8.37 ms or less. Median full-table overlap was 991 ms
and 987 ms respectively. Handle counts returned from 580 to 68 after
every drain.

| Arrivals | Private commit before traffic (KiB) | Six-round boundary medians (KiB) | After idle minute (KiB) |
| ---: | ---: | --- | ---: |
| 1 | 940 | 1,596 → 1,974 → 2,046 → 2,096 → 2,078 → 2,152 → 2,144 → 2,206 | 2,108 |
| 32 | 960 | 1,344 → 1,364 → 1,446 → 2,084 → 2,148 → 2,086 → 2,144 → 2,120 | 2,132 |

The largest increase came later with 32 arrivals. Final readings were
24 KiB apart and stayed unchanged throughout the idle minute. One run
per mode on separate runners cannot establish a plateau or isolate the
effect of connection lifetime. Keep the 512-place opt-in limit.

To check how much of this growth live Crank allocations could explain,
repeat the same 48 rounds with `round_seconds` 28 and enable
`profile_allocations`. Compare `crank_allocations.peak_live_bytes` with
the change in private commit in that same run. The profile also reports
total bytes allocated, allocations, frees and live bytes at exit. Missing
or empty profiles, unequal allocation and free counts, and nonzero live
bytes after shutdown fail the profiled run. The hook changes allocation
overhead and excludes Winsock and heap retention. Use uninstrumented
runs for latency comparisons.

Download each profiled `windows-churn.json` into a separate directory.
Compare the serial and 32-arrival reports offline on any platform with
`python -m tools.bench.server_windows_profiles serial/windows-churn.json burst/windows-churn.json`.
Both reports must have the same commit and Windows platform string.
The tool rechecks round counts, timing, allocation balance and the idle
minute. It also requires 512 extra handles at full occupancy and a return
to each process's initial count after every drain, at each boundary and
throughout the idle minute.

The JSON output compares the final idle reading minus the pre-traffic
reading with peak live Crank bytes for each process. It also shows the
differences between modes (32 arrivals minus serial). The peak spans the
whole run. It cannot tell how many bytes were live at either reading.
Matching Windows versions do not imply identical machines.

At `b0c288a1` the profiled [serial](https://github.com/CristianNichifor/crank-lang/actions/runs/53278161987)
and [32-arrival](https://github.com/CristianNichifor/crank-lang/actions/runs/53278164592)
runs each verified 49,152 replies over 48 matched rounds. Both passed
offline replay. Handles rose from 68 to 580 at full occupancy and
returned to 68 after every drain. Private commit stayed unchanged at
all four idle samples in each run.

| Arrivals | Before traffic (KiB) | After idle minute (KiB) | Growth (KiB) | Peak live Crank bytes |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 964 | 2,028 | 1,064 | 116,800 |
| 32 | 956 | 2,196 | 1,240 | 116,800 |

Each process recorded five allocations totaling 116,800 bytes, five
frees and zero live bytes at exit. Even the peak tracked payload was
less than one ninth of the private commit increase in each run. These
counters cannot explain the growth on their own. Measure Windows heap
retention and socket costs separately before changing the slot limit.

### Turnover control

Run [Windows server churn](../../.github/workflows/server-windows-churn.yml)
twice on the same revision with `arrivals=1`, `rounds=48`, `round_seconds=28`,
`repeats=1` and `profile_allocations=true`. Leave `resident` off for the first
run and set `resident=true` for the second. The second run connects only
512 times. Each peer stays open for 1,329 seconds and handles 96 replies.
This keeps the 12-second first-echo ramp, second pass over the full table,
49,152 verified replies, final drain and idle minute of the serial run.
The original serial run makes 24,576 connections.

The resident control checks first-echo start times, connection lifetimes
and sample boundaries within 250 ms. Its first 47 boundaries must still
have 512 extra handles. Only the last round drains and returns to the
initial handle count. A disconnect or unexpected echo fails the run.

Compare the two artifacts offline with
`python -m tools.bench.server_windows_profiles --resident serial/windows-churn.json resident/windows-churn.json`.
Use `full_private_medians_bytes` for the eight six-round blocks at equal
occupancy. Boundary readings have different occupancy until the final
drain. A negative `resident_minus_serial.private_growth_bytes` means less
growth after one idle minute with persistent peers. The two processes
spend different amounts of time at capacity. Repeat the pair before
attributing any difference to turnover. Neither trial separates heap
retention from Winsock allocations.

Persistent peers reduced private commit growth after the idle minute
in both run orders. Each process verified 49,152 echoes. Growth is the
final idle measurement minus the pre-traffic measurement, in KiB.

| Revision | First run | Second run | Growth with refills | Growth with persistent peers |
| --- | --- | --- | ---: | ---: |
| #604 | [Refills](https://github.com/CristianNichifor/crank-lang/actions/runs/53313523567) | [Persistent](https://github.com/CristianNichifor/crank-lang/actions/runs/53313526688) | 1,320 | 280 |
| #607 | [Persistent](https://github.com/CristianNichifor/crank-lang/actions/runs/53322300579) | [Refills](https://github.com/CristianNichifor/crank-lang/actions/runs/53322303323) | 1,100 | 260 |

All four processes returned from 580 handles to 68 and freed all five
tracked allocations (116,800 bytes). On #607 the full-table median stayed
at 1,256 KiB across all eight blocks with persistent peers. With refills
it rose from 1,740 to 2,108 KiB. Separate machines and different connection
lifetimes limit attribution. Keep the 512-slot limit and compare partial
refills at the same echo count before changing the runtime.

## An echo server

```crk
import "base:mem"
import "core:server"

error Failure { include server.Error, Done = "the client is finished" }

// What a client has not taken yet: rest[sent..]. An idle client holds no block of memory.
type Client { rest: Buffer(u8), sent: usize }

fn nothing(heap: mut Allocator) -> mem.Error!Client {
    return Client { rest: try buffer.reserve(u8, mut heap, 0), sent: 0 }
}

// One step for one client. An error ends this client, never the service.
fn step(door: mut server.Server, client: mut Client, event: server.Event, block: mut []u8, now: time.Instant) -> Failure!void {
    if event.expired { fail Failure.Done }
    mut heap = system_allocator()
    if client.sent < client.rest.len {
        client.sent += try server.write(mut door, event.peer, client.rest[client.sent..])
        if client.sent < client.rest.len { return }
        client.rest = try buffer.reserve(u8, mut heap, 0)
        client.sent = 0
        server.watch(mut door, event.peer, true, false)
    } else {
        let count = try server.read(mut door, event.peer, mut block)
        if count == 0 { fail Failure.Done }
        let sent = try server.write(mut door, event.peer, block[0..count])
        if sent < count {
            // Back pressure: read nothing more from this client until it has taken the rest.
            client.rest = try clone(mut heap, block[sent..count])
            server.watch(mut door, event.peer, false, true)
        }
    }
    server.deadline(mut door, event.peer, now + time.from_seconds(30))
}

fn serve(door: mut server.Server, clock: time.Clock) -> Failure!void {
    mut heap = system_allocator()
    mut clients = try buffer.reserve(Client, mut heap, server.capacity(door))
    for i in 0..server.capacity(door) { try buffer.push(mut clients, try nothing(mut heap)) }
    mut block = try buffer.fill(mut heap, 65536, 0 as u8)
    let none = server.nobody()
    mut events = [64]server.Event { repeat none }
    mut stopping = false
    while !stopping or server.count(door) > 0 {
        let turn = try server.wait(mut door, clock, mut events, time.from_seconds(60))
        let now = time.now(clock)
        for event in events[0..turn.count] {
            let at = server.place(event.peer)
            step(mut door, mut clients[at], event, mut block, now) catch |why| {
                if why == Failure.NotReady { continue }
                server.drop(mut door, event.peer)
                let old = buffer.replace(mut clients, at, try nothing(mut heap))
            }
        }
        if turn.incoming {
            for i in 0..64 {
                let peer = server.accept(mut door) catch { break }
                server.watch(mut door, peer, true, false)
                server.deadline(mut door, peer, now + time.from_seconds(30))
            }
        }
        if turn.stopping and !stopping {
            stopping = true
            server.end_all_by(mut door, now + time.from_seconds(5))
        }
    }
}

fn main(system: Host) -> i32 {
    mut heap = system_allocator()
    let clock = time.monotonic(system)
    mut door = server.open(move system, mut heap) catch { return 3 }
    defer server.close(move door)
    serve(mut door, clock) catch { return 4 }
    return 0
}
```

A program has one server, because `open` uses up the `Host`. Take what else the program needs of it
before: `time.monotonic(system)`, `os.args(system, ..)`, a folder of `system.files`.

## The calls

| Call | Result |
| --- | --- |
| `server.open(move system, mut allocator) -> Error!Server` | takes the listener and allocates the table. The server must be closed (E331). `NoGrant`, `NoBackend`, `OutOfMemory` |
| `server.wait(mut door, clock, mut events, limit) -> Error!Turn` | waits for at most `limit`; see below |
| `server.accept(mut door) -> Error!Peer` | takes one client and never waits. `NotReady`: nobody is there. `Full`: no place or no descriptor is free. `Stopping` |
| `server.accept_with(mut door, policy) -> Error!Peer` | accepts one client with an [option policy](#accepted-socket-options) |
| `server.set_no_delay(mut door, peer, enabled) -> Error!void` | sets `TCP_NODELAY` for this peer |
| `server.set_keep_alive(mut door, peer, enabled) -> Error!void` | sets `SO_KEEPALIVE` for this peer |
| `server.no_delay(ref door, peer) -> Error!bool` | reads the effective `TCP_NODELAY` value |
| `server.keep_alive(ref door, peer) -> Error!bool` | reads the effective `SO_KEEPALIVE` value |
| `server.read(mut door, peer, mut into) -> Error!usize` | one read of at most 64 KiB; 0 on a nonempty slice means that the client ended its side. `NotReady` |
| `server.write(mut door, peer, data) -> Error!usize` | one write of a prefix; 0 means that the client takes nothing now |
| `server.finish(mut door, peer) -> Error!void` | ends our side after all that was written; the client can still send |
| `server.drop(mut door, peer)` | closes the connection and frees its place |
| `server.watch(mut door, peer, reads, writes)` | what `wait` looks at for this peer, until the next `watch` |
| `server.deadline(mut door, peer, instant)` | the peer is reported as `expired` from then on, in place of its deadline before |
| `server.end_all_by(mut door, instant)` | no deadline is later than this, also of peers without one and of new ones |
| `server.address(door, peer) -> Error!net_address.Address` | the address of the client |
| `server.capacity(door)`, `server.count(door)` | the places, and the connections that are open |
| `server.place(peer) -> usize` | the index of the peer below `capacity`, for a table of the program |
| `server.nobody() -> Event` | an event of no connection, to fill a list with |
| `server.close(move door)` | closes the door and every connection |

`wait` gives a `Turn { count, incoming, stopping }`:

- `events[0..count]` are `Event { peer, readable, writable, expired }`, each peer at most once. A turn reports at
  most 256 ready peers and 128 expired ones; the list must not be empty.
- Expired peers come first and fill at most half of the list. A peer that is ready or expired and is left alone is
  reported again by the next `wait`, so drop an expired peer or give it another deadline.
- When more peers are ready than the list holds, the system goes round among them. Nobody is left out.
- `incoming`: a client is at the door. Take a limited number, such as 64, so that others get their turn.
- A client that closed or failed is reported as ready for what is watched; the next read or write says what happened. A peer that
  is watched for nothing is only reported when its deadline passes.
- `wait` never sleeps past the first deadline. It may come back early with nothing.

After `accept` nothing is watched and there is no deadline. Set both. Set the deadline when a *request* begins and do not
move it for each byte: that ends a client that sends one byte a second.

## Accepted socket options

Use `server.accept` to keep the host's accepted socket settings.
Use `server.accept_with` to request changes before the first read or
write. Each field of `server.AcceptPolicy` takes `server.Setting.On`,
`server.Setting.Off` or `server.Setting.Default`. The last leaves that
option untouched, including any value inherited from the listener.

- `no_delay` controls `TCP_NODELAY`. Turning it on disables Nagle's
  algorithm for outgoing writes.
- `keep_alive` controls `SO_KEEPALIVE`. The host chooses the probe timing.
  Use `server.deadline` separately to bound a request.

Each policy applies to one accepted socket. A failed policy closes the new
peer and releases its place. A later setter affects only its named peer.
The getters ask the host for the current value each time. A stale name
gives `PeerGone` even after slot reuse. An unsupported option gives
`UnsupportedOption`. Other failures to read or change an option give
`OptionFailed`. A successful setter remains in effect if a subsequent
setter fails.

Run the [one-client example](../../examples/server-options/main.crk) on Linux
or macOS. On Windows add [the experimental flag](#windows-trial).

```sh
python3 crank-stream --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 \
    --max-connections 1 --clock examples/server-options/main.crk
```

Once the launcher reports that it is listening, connect from a second
terminal and wait for the example to close the connection.

```sh
python3 -c "import socket; s = socket.create_connection(('127.0.0.1', 8080)); s.recv(1); s.close()"
```

The example reads both options immediately after acceptance, changes
them on the same peer and reads them again. On a host supporting both
options the server prints

```text
TCP_NODELAY true SO_KEEPALIVE false
TCP_NODELAY false SO_KEEPALIVE true
```

To compare latency, run the same workload on the same host with plain
`accept` and with one option changed. Record the effective values for
each run. Measure the delay from the scheduled send to the actual send
separately from the socket round trip. A recurring delay alone cannot
identify a TCP cause.

## Back pressure

Watch a client that does not take its answers for writing only. Its bytes then stay in the kernel, and its sending stops. While every place
is taken `wait` does not look at the door: clients wait in the queue of the system, and the loop sleeps. On Linux and macOS the same
holds when the process has no descriptor left. Then the loop looks again ten times a second and at each `drop`, whatever else the program calls.
When the system cannot watch the door at all, `open` gives `WaitFailed`.

## Names

A `Peer` is a small value that can be copied. It gives no access without the server, and cannot be made
outside `core:server` (E206). After `drop` its name is dead: `read`, `write`, `finish` and `address` give `PeerGone`, and `drop`, `watch` and
`deadline` do nothing. This also holds for an event later in the same list, and when the place has a new client. A name never
comes back.

An index of `place` does belong to the next client after a `drop`. So take new clients after the list of events, as
the example does, or a program that drops *other* peers in the middle of a list must look whether an event is still
about the client in its own table.

Only the native runtime reads socket handles from the table. Each call hands it the
table and the whole name. It compares the name with the place, and the table with the address where it was made. A mistake in
`core/server.crk` therefore gives `PeerGone` or `Lost`, not the socket of another client.

## Memory

On 64-bit hosts the standard table, deadlines and slot index cost
4,160 bytes plus 52 bytes per place on Linux and macOS or 60 bytes per
place on Windows. Windows stores a full pointer-sized socket handle.
`open` allocates this storage once and `--memory-limit` counts it.
The figures exclude stack scratch space and OS socket memory. On Linux the kernel takes about 2.9 KB more for an idle connection. What the program keeps for a client is its own business: the example
keeps no block for an idle one. With 5,000 clients, limit what all of them hold together, not only each.

## Stopping

On Linux and macOS, SIGTERM and SIGINT interrupt `wait` between `open` and
`close`. A second signal changes nothing. Outside that interval signals
have their usual effect. The launcher forwards a stop signal to the child.

On Windows the launcher sets the child's stop event. The server checks
for stop before accepting and polls in slices of at most 25 ms while
waiting. Scheduling can delay the response. Where the server can install
a console handler, Ctrl+C and Ctrl+Break also request a stop. Direct
process termination skips draining.

After a stop request, `wait` reports `stopping` on every turn, and `accept`
gives `Stopping`. Finish existing responses and use `end_all_by` to bound
the time clients can take. When the launcher requests a stop it allows
`--stop-timeout` seconds for the program to exit before forcing termination.

## The grant

The flags are those of [core:listener](listener.md#the-grant), with these differences:

| Flag | Meaning |
| --- | --- |
| `--max-connections N` | Request 1 to 1,000,000 table places on Linux, 1 to 10,000 on experimental macOS or 1 to 512 on experimental Windows. The launcher needs a descriptor limit of at least N + 64 on Linux or N + 66 on macOS and raises the soft limit if necessary. The table size alone gives no guarantee of host capacity. |
| `--experimental-windows-server` | Opt into native Windows `core:server` with `--listen`. |
| `--max-per-address N` | connections of one address at once, where an IPv6 /64 counts as one address. Required when a range goes beyond loopback. Behind a proxy all clients have its address: give the number of connections |
| `--stop-timeout SECONDS` | time allowed to drain after a launcher stop request, 10 by default |
| `--timeout SECONDS` | the program is asked to stop after this long, with the same time to do it; the status is 1 |

- The launcher requests a listen backlog of at least 128 and otherwise the
  configured number of places. The host can cap this value. On Linux the
  cap is `net.core.somaxconn`.
- On Linux the kernel holds about 64 KiB of unread bytes for a client.
- What is beyond `--max-per-address` is closed before a byte is read, like a peer outside the ranges. The runtime counts the places
  when a client comes, which on Linux takes about 8 instructions for each place, and only with a limit below `--max-connections`.
- Someone with an IPv6 /56 or /48 has many /64 networks. The limit slows them down and does not stop them.

A program uses `core:listener` or `core:server`, not both; the launcher refuses it. A [permissions] table must give the code that uses the server
`listen` and `clock` for `open`. Both accept calls and both option setters use `listen`.
`read`, `write`, `address` and both option getters use `network`. Missing permissions give E410. No call of the library or the runtime opens a socket, binds, listens or connects.

## Backends and systems

| Where | `server.open` |
| --- | --- |
| native on Linux, started by `crank-stream --listen` | the server |
| native on macOS, started by `crank-stream --listen` | experimental server (S3) |
| native on Linux or macOS without a launcher grant | `NoGrant` |
| native on Windows, started by `crank-stream --experimental-windows-server --listen` | experimental server |
| native on Windows without the experimental grant | `NoBackend`. The launcher refuses `--listen` for this module without the opt-in flag. |
| interpreter, Clang Wasm, Direct Wasm | `NoBackend`; `crank-stream --listen` refuses these backends |
| WASI, components, freestanding Wasm | E209 at the import |
| native with connections fixed at the build or with task I/O under `--parallel-io` | `NoBackend` |

A program that does not import `core:server` has the same generated code as before on every backend.

Run the tests with `python3 -m unittest tests.test_server`. On Linux,
`CRANK_NIGHTLY=1` adds the case with 5,000 clients.

The shared native server contract is available with
`python3 -m unittest tests.test_server.ServerContract`. It checks deadline expiry, wakeups from
connections, client data and stop signals, draining pending responses during stop, and slot reuse
after EOF or reset. It also checks that stale peer names cannot affect a replacement connection
and that a one-entry event list makes progress. Run the contract on
Linux and macOS with Clang. Every case must execute on each host to
establish parity. Descriptor and memory measurements that use `/proc`
or `prlimit` stay in the Linux tests.

On Windows with Clang, run
`python -m unittest tests.test_server.Launcher tests.test_server.WindowsContract`.
The launcher cases check default refusal. The Windows contract shares
readiness, deadline and slot reuse cases with the other hosts. It also
checks opening a 512-place table, per-address quota release, timeout
shutdown and HTTP item persistence across a restart. Opening the table
alone does not establish how many clients a host can serve.
