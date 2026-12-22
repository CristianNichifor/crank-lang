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
Transfer-Encoding, Expect, upgrades, duplicate lengths, folded headers,
and unsupported connection options cause a 400 response and close.
There is no TLS, compression, authentication or persistent database.
