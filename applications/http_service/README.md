# HTTP service

A JSON store over HTTP/1.1 on 127.0.0.1, for up to eight clients at once.

```sh
mkdir -p data
./crank-stream --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 --max-connections 8 \
    --clock --files data applications/http_service/main.crk
curl -X PUT -d '{"x": 1}' http://127.0.0.1:8080/items/first
```

| Request | Answer |
| --- | --- |
| `GET /health` | `{"status":"ok"}` |
| `GET /items` | the names as a JSON list, in the order of their bytes |
| `GET /items/NAME` | the value as it was written, or 404 |
| `PUT /items/NAME` | 201 for a new item, 204 for one that was there; the body is JSON |
| `DELETE /items/NAME` | 204, or 404 |

`HEAD` is right wherever `GET` is. A name has 1 to 64 letters, digits, `-`, `.`, `_` and `~`. What follows
a `?` is ignored. A body comes with a length or in chunks. Requests may come behind one another
without waiting for the answers.

## Who listens

[crank-stream](../../tools/connected_stream/README.md#listen-for-a-service) binds the address and hands the open listener
to the program, which takes it with [core:listener](../../docs/reference/listener.md) and serves clients until it is
stopped. `--accept-from` says who may connect; there is no default. `--max-connections` is the number of clients at
once, at most 8; the next ones wait until a place is free. Each client has a place in the listener's table, and the
program keeps one session for each place. The items are in `items/items.kv` of the `--files` folder, which no two
programs may use at once.

With `-- --clients N` the program ends, with status 0, when N clients have come and gone; the tests use it. Without
it the service runs until the launcher is stopped, which ends it at once: what was answered is in the file, a
request in the middle gets no answer. Native builds only.

`listen.crk` is the service for two clients that are named in advance, under [crank-stream](../../tools/connected_stream/README.md) on all four backends:

```sh
./crank-stream applications/http_service/listen.crk --backend native --network --clock \
    --guest-listen 127.0.0.1:8080 --peer 127.0.0.1:43000 --also-peer 127.0.0.1:43001
```

It takes the two clients of `endpoints.crk`, by address and port, one after the other. It keeps the items in
memory only, and the times below do not hold: only `--timeout` ends a silent client.

## Limits

| What | Limit | Answer |
| --- | --- | --- |
| head of a request | 8 KiB | 431 |
| body | 64 KiB | 413 |
| chunk extensions and trailers of a request | 4 KiB | 413 |
| items | 500 | 507 |
| a request, from its first byte to its last; for the body once more after 100 Continue | 10 s | 408 |
| between two requests | 30 s | closed |
| until the answers are taken | 10 s | closed |

Nothing is read from a client while it has not taken its answers. After any of 400, 408, 411, 413, 417, 421, 431, 501 and 505 the connection
ends, since where the next request would start is not certain. The service then still reads
and drops for up to a second, so that no reset takes the answer away.

The parser is [core:http](../../docs/reference/http.md). It takes what ordinary clients and proxies send: HTTP/1.0,
targets with `http://` and a host, any field name, `Upgrade` (ignored), chunk extensions and trailers (dropped), and
`Expect: 100-continue`, which is answered before the body.

| Refused | Answer |
| --- | --- |
| no `Host` in HTTP/1.1, two of them, or one that names no host, such as `[1.2]` | 400 |
| a length beside a coding, two lengths, a list of lengths, a coding in HTTP/1.0 | 400 |
| CR or LF alone, control bytes, white space before a colon, folded lines | 400 |
| white space beside a chunk size, but not before a `;`; a tab in `Content-Length` or `Transfer-Encoding` | 400 |
| an expectation other than `100-continue` | 417 |
| a target with `https://`, since the connection is not secured | 421 |
| `CONNECT`, and codings other than `chunked` | 501 |
| a major version other than 1 | 505 |

There is no TLS and no sign-in.

## What is kept

The file has the format of [kv](../kv/README.md). Changes are appended and synced before any answer
that tells of them is sent, once for all clients that were ready. A part of a record at the end, left by a crash,
is dropped at the next start. Any other damage stops the service with status 2 and the file as it was. When a change
cannot be written, the program ends without an answer.

```sh
python3 -m unittest tests.test_http_service
./crank test --backend all applications/http_service/checks.crk
```

`oracle.py` is a model that shares nothing with the program.
