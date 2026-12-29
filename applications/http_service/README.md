# HTTP service

A JSON store over HTTP/1.1, for up to 10,000 clients at once on Linux.

```sh
mkdir -p data
./crank-stream --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 --max-connections 1000 \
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
to the program, which takes it with [core:server](../../docs/reference/server.md) and serves clients until it is
stopped. `--accept-from` says who may connect; there is no default. `--max-connections` is the number of clients at
once; the next ones wait until a place is free. `--max-per-address` is the number for one address, needed when
others than this machine may connect. The items are in `items/items.kv` of the `--files` folder, which no two
programs may use at once.

One loop serves all. It looks only at clients with whom something happened: a request costs about 5,000 instructions
in user space with 0 and with 5,000 silent clients beside it (measured, `GET /health`). A place takes about 350 bytes, for a
client between two requests too (measured, 10,000 places against 8).

SIGTERM or SIGINT to the launcher stops the service. Nobody new gets in, clients between two requests are let go, and a request that
has begun is still answered, with `Connection: close`. Queued replies drain, but the service does not start
another turn of pipelined requests. It releases the unread pipeline bytes immediately so that clients
finishing a request can still use the shared budget while replies drain. After 5 seconds the rest is closed.
The status is 0.

With `-- --clients N` the program ends, with status 0, when N clients have come and gone; the tests use it. Later ones
are closed without an answer. Native builds on Linux only.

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
| what all clients together make the service keep: requests that are not whole, answers not taken | 32 MiB | 503 |
| a request, from its first byte to its last; for the body once more after 100 Continue | 10 s | 408 |
| between two requests | 30 s | closed |
| until the answers are taken | 10 s | closed |

At most 16 requests that one client sent behind one another are answered before the others have their turn.
Nothing is read from a client while it has not taken its answers. After any of 400, 408, 411, 413, 417, 421, 431, 501, 503 and 505 the connection
ends, since where the next request would start is not certain. The service then ends its side, and still reads
and drops for up to a second, so that no reset takes the answer away.

When a request times out, the service releases its partial headers and body immediately.
Only the pending 408 reply counts against the shared budget while the client reads it.
The last quarter of the 32 MiB is only for clients that hold at most 16 KiB, so that large requests cannot shut small ones out.
A change is never answered with 503 once it is made: its answer, of less than 1 KiB, may go beyond the budget, once for each
client. When the memory of the program itself is not enough for a client, that client is closed and the others go on.

The parser is [core:http](../../docs/reference/http.md). It takes what ordinary clients and proxies send: HTTP/1.0,
targets with `http://` and a host, any field name, `Upgrade` (ignored), chunk extensions and trailers (dropped), and
`Expect: 100-continue`, which is answered before the body. If the waiting request and interim reply would exceed
the budget, the service sends 503 directly and leaves earlier replies in order.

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

## Progress while a reply waits

The [loopback trial](../../docs/guides/ci.md#progress-beside-a-slow-reader)
checks every active connection during each second of backpressure. Its first
batch must see the acknowledged write and its second must still get 404 for
the write queued behind the slow reader's replies. Each check replaces one
GET in the usual batch. Both batches must finish within that second. Their
times contribute to the read latency samples.

In the service report, each client's `visibility_us` records when each
batch finished, in microseconds from the start of its second. This includes
pacing and scheduling. A late reply stays in its original second and fails
the check. The summaries by pipeline depth identify the last client to
finish each check in `latest_active_us` and `latest_tail_us`. After the
drain the queued write must be readable too. A new process then verifies
both values for every window.

The separate `turnover` trial fills a server configured for 128 connections.
Twelve clients keep reading at the usual pipeline depths. A thirteenth
worker cycles through the other 116 places, closing one connection and
verifying a GET on its replacement each time. It checks every rotating
connection before and after each four-second window. Each persistent
reader and the replacement worker must finish a batch in every second.
The trial checks shutdown and reopens the store in a fresh process.

Each window reports the replacement worker's `turnover.batch_us` separately
from the persistent readers' `by_depth` latencies. A replacement sample
includes closing through EOF, connecting and reading the first full reply.
The ordinary CI run uses one window. The sustained run uses eight on the
same server.

The sustained run also starts a fresh process with 1,000 places for
`extended_turnover`. Over eight windows every one of the 988 rotating
places must be replaced at least once. The twelve persistent readers
keep the same progress requirement. Linux also runs `linux_turnover` at
10,000 places and must replace all 9,988 rotating connections. Each window
checks all connections before and after the paced reads. Only the Linux
10,000-place replacement worker uses a 2.5 ms tick. All sizes check orderly shutdown
and read all thirteen stored values after restart. These measurements
describe loopback service at the configured limits. They do not establish
the maximum number of HTTP clients.
