# Checked TCP echo through borrowed Crank streams

Run from the repository root with Clang and Node available.

```sh
python3 tools/checks/loopback_echo/run.py
python3 -m unittest discover -s tests -p test_loopback_echo.py
./crank test tools/checks/loopback_echo/client.crk --backend all
```

The Python fixture grants only IPv4 loopback on 127.0.0.1. It binds an
ephemeral listener, checks its assigned address, restricts the outbound
grant to that exact endpoint and checks the accepted peer. Only after
those checks does the harness start the Crank client.

The client borrows input and output streams and sends one eight-byte
binary request. The harness relays that request over the checked TCP
connection. The Python peer receives the complete frame, sends its
response and closes. The interpreter uses byte callbacks. Native and
both Wasm builds use pipes. The Node adapter supplies read and write
callbacks with a maximum of two bytes per read. Each child has bounded
waits and inherits no socket descriptor.

The client returns 0 for an exact echo, 1 for a stream error, 2 for a
short reply and 3 for changed bytes. The Python tests inject truncation
and corruption on the peer side and check all four execution paths.

The host owns both sockets. The fixture demonstrates stream I/O over a
host-mediated TCP connection. Guest socket operations, WASI 0.2 socket
resources and task scheduling remain open.
