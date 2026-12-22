# Linux HTTP reactor

This benchmark application serves either a five-route feed or the 19-route
Conduit API. The Linux C11 host owns sockets and dispatches complete requests
to a bounded pthread pool. [Crank](worker.crk) classifies each route, checks
JSON syntax and writes the HTTP response into a caller-owned buffer. The
[Go adapter](service/main.go) parses headers and typed payloads, authenticates
requests, runs PostgreSQL queries and serializes the response body.

The host and adapter are trusted native code. Each concurrent call gets
separate writable storage. A Crank trap can end the process. This application
measures the combined system and runs outside the Crank guest launcher.

## Build and check

Run from the repository root on Linux with Clang, a C11 compiler, pthreads
and Go 1.27.4 or newer with cgo. Only the application adapter needs Go and
its pinned modules. The first build needs access to a Go module proxy or a
populated cache.

```sh
applications/reactor/build.sh outputs/reactor
./crank test applications/reactor/worker.crk --backend all
python3 applications/reactor/transport/test_server.py
(cd applications/reactor/service && go test ./... && go vet ./...)
```

Set `SERVER` to the absolute path of `outputs/reactor/server`. Follow the
[local comparison guide](bench/README.md) to create isolated database copies,
run the upstream conformance suites and compare worker counts. Use disposable
local data only. The benchmark uses plaintext HTTP and fixture identities.

## Operating limits

- Select `REACTOR_APP=feed` or `REACTOR_APP=conduit`. Set `DATABASE_URL`
  to the corresponding PostgreSQL database and supply `JWT_SECRET`.
- The default address is 127.0.0.1 on port 8080. Set `HOST`, `PORT` and
  optionally `EXTRA_PORT` to serve both listeners from the same process.
- `WORKERS` defaults to eight and accepts 1 through 256. `MAX_INFLIGHT`
  limits outstanding jobs and responses to at most 1,024. The default is
  the larger of 128 and four times the worker count. Excess work can return 503.
- The host supports HTTP/1.1 keep-alive and ordered pipelining. Headers and
  bodies are each limited to 16 KiB, responses to 1 MiB and aggregate input
  storage to 256 MiB. Idle connections expire after 90 seconds. Requests
  using transfer encoding, protocol upgrades or Expect are unsupported.
- The server sends uncompressed JSON. PostgreSQL work has an eight-second
  context deadline. Shutdown waits for active handlers. Hardware and file
  descriptor limits affect capacity.
