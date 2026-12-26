# UDP with an exact peer grant

Use `core:udp` from a hosted program with the `network` permission. Launch
it with Python 3 and grant one numeric peer. For example, with a UDP echo
server listening on local port 8080, save the following as `echo.crk`.

```crk
import "core:host"
import "core:net_address"
import "core:udp"

fn main(system: host.Host) -> i32 {
    let peer = net_address.parse_endpoint("127.0.0.1:8080") catch return 1
    mut socket = udp.connect(move system, peer) catch return 2
    defer udp.discard(move socket)
    udp.send(mut socket, "ping") catch return 3
    mut reply = [4]u8 { repeat 0 }
    let n = udp.receive(mut socket, mut reply) catch return 4
    if n != 4 { return 5 }
    print(n)
    return 0
}
```

```sh
python3 tools/connected_stream/udp.py echo.crk --backend native --peer 127.0.0.1:8080 --wait 2 --timeout 15
```

The example prints 4 on receipt of four bytes. Run the self-contained
loopback tests from the checkout with
`python3 -m unittest discover -s tests -p test_udp.py`. These exercise the
interpreter, native, Clang Wasm (`wasm`) and Direct Wasm (`direct-wasm`).
Both Wasm routes need Node. The adapter supplies no WASI, freestanding,
component, worker or listener mode.

## Socket lifetime and packet limits

`connect` consumes the host. A missing grant, another mode or a different
peer returns `ConnectionNotGranted`. The launcher accepts IPv4 or bracketed IPv6
with a nonzero port. It rejects names, wildcard, multicast, scoped and
IPv4-mapped IPv6 addresses. The OS chooses a local endpoint. The launcher
uses a connected UDP socket, checks the connected address and checks each
sender. UDP provides no authentication or delivery guarantee.

Each `send` submits exactly one payload, including an empty one.
`udp.max_payload()` is 65,507 bytes for both families. A larger send fails
locally with `DatagramTooLarge`. A smaller packet can still fail due to OS or
path limits. Each successful `receive` fills the returned prefix of the
destination. Zero means an empty packet. Even a zero-capacity destination
consumes one packet. A packet larger than the capacity or adapter limit is
discarded whole with `DatagramTooLarge`, leaving the destination unchanged.

`--wait` bounds each socket operation in seconds (default 5). After
`TimedOut` on a transfer or `DatagramTooLarge`, the guest can issue another command.
No automatic retransmission occurs. End the session after other errors.
Call `udp.close(move socket)` to check channel closure or defer
`udp.discard(move socket)`. The launcher closes its socket at channel EOF
or on failure. A separate `--timeout` (default 30 seconds from guest
launch) terminates a stalled guest, including blocked pipe operations.

## Hosted mode 3

The [network channel](../../HOST-ABI.md#network-channel) carries a
19-byte opening request. Byte zero gives the length of the
`net_address.encode_endpoint` bytes that follow, padded to 18 with zeros.
The host compares the entire frame to its grant before opening a socket.
After a successful reply, each command carries one opcode and a two-byte
big-endian size. Send (1) appends that many payload bytes. Receive (2)
specifies the capacity. Sizes above 65,507 or unknown opcodes end the session.

Each request gets a one-byte status (0 success, 1 denied, 2 timeout,
3 too large, 4 failure). Only a successful receive appends a two-byte
big-endian length and that many bytes. EOF closes the session.
