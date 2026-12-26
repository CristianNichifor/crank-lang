# Reuse a granted TCP connection for HTTP/1.1

`core:http_exchange` borrows a [net.Connection](net.md) for one operation
at a time. Claim the connection with `net.take`, `net.dial` or
`net.accept_once` and arrange cleanup with `defer net.discard(move conn)`.
The same network permission, launcher grants and target restrictions apply.
A Host header supplies no network authority.

The [client](../../tests/fixtures/http-client.crk) and
[server](../../tests/fixtures/http-server.crk) run a HEAD request followed by
a binary POST on one connection. Run the loopback test on all four hosted
backends from the repository root.

```sh
python3 -m unittest discover -s tests -p test_http_exchange.py
```

## Client

Call `http_exchange.request(mut conn, method, target, authority, body, close, mut head, mut into)`.
The writer prepares the whole request head before sending any bytes.
The same storage receives the reply head. Inspect the returned
[http.Response](http.md) and use only `into[0..reply.body_length]`.
HTTP error statuses such as 404 return a response. For HEAD and 304 the
advertised length still has to fit `into.len`, but no body is read.

## Server

Call `http_exchange.read_request(mut conn, mut head, mut body)`.
The returned [http.Request](http.md) gives the method in
`head[0..req.method_end]`, the target in
`head[req.method_end + 1..req.target_end]` and the payload in
`body[0..req.length]`. Decide how to respond before reusing the head.

Call `http_exchange.write_response(mut conn, status, reason, body, head_only, close, mut head)`.
Set `head_only` for HEAD. For HEAD or 304 pass the representation as
`body` so the writer can advertise its length without sending its bytes.
Use an empty body for 204 and 205. Set `close` when the request specifies
`req.close` or the server is done.

## Limits and failure

Reuse a connection only after a complete exchange when neither side
requested close. Bound the number of exchanges in the application.
The module reads heads one byte at a time to leave adjacent messages
untouched, then uses exact reads and full writes for payloads. This trades
extra host calls for simple buffer reuse. Calls block. Configure a launcher
timeout separately.

Incoming heads and declared lengths exceeding caller storage give
`HeadLimit` and `BodyLimit`. An outgoing head that cannot fit gives
`NoRoom`. The [head writer](http-write.md) and [parser](http.md) document
which bytes they take. Malformed framing and informational replies give `InvalidHead`.
Chunked messages, CONNECT and expectations have
[errors of their own](http.md#refusals). Unexpected EOF and other
network errors propagate from `core:net`. On failure discard the
connection and treat receive buffers as partial. No operation retries a
request or opens a new connection.
