# Request one TCP connection from Crank

On POSIX and Windows, all four backends can ask the launcher to
dial one numeric TCP peer or listen for one connection. Both modes need
`--network` and a project that permits the network effect. The launcher
keeps the TCP socket and gives the guest a single `net.Connection`.
On Windows, run `python crank-stream` in place of `./crank-stream`.
Use `--backend wasm` or `--backend direct-wasm` for hosted Wasm with Node.

Use an exact peer from trusted configuration. This client requests
127.0.0.1 on port 8080 and sends four bytes.

```crk
import "core:host"
import "core:net"
import "core:net_address"

fn main(system: host.Host) -> i32 {
    let peer = net_address.parse_endpoint("127.0.0.1:8080") catch return 1
    mut conn = net.dial(move system, peer) catch return 2
    defer net.discard(move conn)
    mut sent: usize = 0
    net.write_all(mut conn, "ping", mut sent) catch return 3
    return 0
}
```

With a service already listening at that address, run the client with

```sh
./crank-stream client.crk --backend native --network --guest-dial --peer 127.0.0.1:8080
```

For a server, give the launcher both the listening address and the
permitted **source** address and port of the client. The client must
bind that source port before connecting. For example, run a guest using
`net.accept_once(move system, local, peer)` with

```sh
./crank-stream server.crk --network --guest-listen 127.0.0.1:8080 --peer 127.0.0.1:9000
```

Here `local` is the parsed 8080 endpoint and `peer` is the parsed 9000
endpoint. Use a separate service or client for each example. The dial
example lets the OS assign a source port.

## Grant and lifetime

- Each call consumes the Host, including on failure. No grant, a wrong
  mode, host OS permission denial or mismatched endpoints give
  `ConnectionNotGranted`. A preconnected grant
  can only be claimed with `net.take`. Using `net.take` in a request launch
  leaves the launcher without a request and it exits with status 1.
  A request never goes to a TCP peer.
- The launcher compares direction, family, exact numeric bytes and
  nonzero port before creating a socket. It rejects wildcard, scoped
  and IPv4-mapped IPv6 endpoints. Both listener endpoints must belong to
  one family. There is no name lookup, retry, fallback or peer authentication.
- A listener binds and checks its assigned address, listens and closes
  after the first accept. A wrong peer fails the whole attempt. Both
  operations verify the connected peer before returning a stream.
- Setup timeout gives `TimedOut`. Other socket failures give `ConnectionOpenFailed`.
  Errors on the control pipes can give `ConnectionReadFailed`, `ConnectionWriteFailed` or
  `UnexpectedEof`. Failed setup exits the launcher with status 1 even
  if the guest handles the error.
- The socket attempt gets its own `--timeout` budget. Guest and idle
  timers include waiting for the request and pause during synchronous
  socket setup. Only TCP payload counts toward `--request-bytes`.
  Existing [stream transfer and cleanup rules](README.md) apply.
