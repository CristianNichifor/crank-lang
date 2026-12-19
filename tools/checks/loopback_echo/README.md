# Checked TCP echo through borrowed Crank streams

Run from the repository root with Clang and Node available.

```sh
python3 tools/checks/loopback_echo/run.py
python3 -m unittest discover -s tests -p test_loopback_grants.py
python3 -m unittest discover -s tests -p test_loopback_echo.py
./crank test tools/checks/loopback_echo/client.crk --backend all
```

The Python fixture runs each build twice, once on IPv4 loopback
(`127.0.0.1`) and once on IPv6 loopback (`::1`). Each run grants only its
own family. IPv6 listeners require `IPV6_V6ONLY`. The fixture binds an
ephemeral listener, checks its assigned address and grants a dial to
that exact endpoint. It narrows the allowed peers to the client's
local address and port. The address returned by `accept` and
both ends of the accepted socket must match the expected pair. A different
loopback client at the head of the queue fails the run.

The private host grants allow one bind, one dial and one accept. Each
attempt spends its grant on entry, even on failure. The harness closes the
listener before handing off the accepted stream. Only after those checks
does it start the Crank client.

The client borrows input and output streams and sends one eight-byte
binary request. The harness relays that request over the checked TCP
connection. The Python peer receives the complete frame, sends its
response and closes. The interpreter uses byte callbacks. Native and
both Wasm builds use pipes. The Node adapter supplies read and write
callbacks with a maximum of two bytes per read. Each child has bounded
waits and inherits no socket descriptor.

The client returns 0 for an exact echo, 1 for a stream error, 2 for a
short reply and 3 for changed bytes. The Python tests inject truncation
and corruption on the peer side and check all four execution paths on
both families. They inspect the connected sockets during each exchange
and verify that a missing or wrong-family outbound grant prevents
`connect` from running.

The host owns both sockets. The fixture demonstrates stream I/O over a
host-mediated TCP connection. Guest socket operations, WASI 0.2 socket
resources and task scheduling remain open.
