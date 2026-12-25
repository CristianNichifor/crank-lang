# HTTP over a granted connection

The Crank entry point owns one TCP connection from `net.take`. It reads
and frames HTTP/1.1 with the [incremental reader](../../docs/reference/http-stream.md), parses JSON with `core:json`, writes replies with
`net.write_all` and closes the connection. Each request runs sequentially.
A pipelined request stays in the receive buffer until the preceding reply
has been written.

Run the loopback exchanges and parser tests from the checkout root.

```sh
python3 tests/test_crank_http.py -v
./crank test applications/crank_http/main.crk --backend all
```

The Python test grants a connected stream to each of the four engines and
acts as the HTTP client. On POSIX it also tests an inherited listener with
the native Crank guest. To run with your own supervisor, inherit a
listening TCP socket as descriptor 3 and replace both numeric endpoints
with the listener and the permitted client's exact source address and port.

```sh
./crank-stream applications/crank_http/main.crk --network --backend native \
    --fd 3 --accept-local 127.0.0.1:8080 --peer 127.0.0.1:43000 --timeout 45
```

The [launcher](../../tools/connected_stream/README.md) controls endpoint
permissions and the session deadline. The guest cannot listen for arbitrary
peers. One session ends at client EOF, an explicit `Connection: close`,
a framing failure or a transport error.

| Request | Successful JSON response |
| --- | --- |
| `GET /health` | `{"status":"ok"}` |
| `POST /sum` with `[4,-1,2]` | `{"sum":5}` |

Send an array of signed 32-bit decimal integers, without fractions or
exponents. The service sums in signed 64-bit arithmetic. Invalid arrays
return 400 and unknown routes return 404. Both allow another request.

This example uses the [bounded HTTP/1.1 parser](../../docs/reference/http.md). Include one Host
header and, for `POST /sum`, one decimal Content-Length. The header section
including the final blank line and the body each have a 4096-byte limit.
Transfer-Encoding, an expectation, duplicate lengths, folded headers and a
target that names a host cause a 400 response and close. Upgrade and unknown
connection options are ignored. An HTTP/1.0 request is answered and closed.
There is no TLS, compression, authentication or persistent database.

## Two concurrent connections

[concurrent.crk](concurrent.crk) is a separate native health service. It
runs two tasks in one guest, each handling one request on its own TCP
connection. Run the [loopback fixture](../../tests/test_crank_http_concurrent.py)
from the checkout root.

```sh
python3 -m unittest discover -s tests -p test_crank_http_concurrent.py -v
./crank test applications/crank_http/concurrent.crk --backend all
```

The Python fixture opens both connections on 127.0.0.1 and passes the
[connected socket grants](../../docs/reference/net.md#independent-native-grants)
to `crank-stream` with `--backend native --network --clock --parallel-io
--threads 2`. It withholds the last byte of the first request until it
receives `200 OK` with body `ok` on the second connection. Finishing the
first request then produces the same reply. Both sockets close after the
tasks join. The four-engine command checks routing only.

The launcher must reserve slot 1 for a trusted supervisor. Either slot
accepts `GET /health`. Only slot 1 can issue `POST /stop` with
`Content-Length: 0`. That request returns 202, signals cancellation to
a pending reader and lets an accepted response finish within the original
deadline. The guest exits 0 on graceful shutdown. The same request on
slot 0 returns 403. A mismatched peer grant fails before guest execution
with launcher status 1 and `endpoint not granted`.

Each reader has a 4096-byte header buffer. An unterminated head at that
limit or a positive body length returns 400. Both tasks share a two-second
monotonic deadline including writes. A stalled partial head yields guest
status 124, independent of the launcher's ten-second session timeout.
There is no keep-alive or listener loop in this variant.
