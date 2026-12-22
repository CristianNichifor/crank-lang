# Connect a Crank guest to a TLS service

On a POSIX host with Python's `ssl` module, add both TLS options to
[`crank-stream`](README.md). For example, start a local TLS service on
127.0.0.1 port 8443 with a certificate for `echo.test` and save its issuing
CA in `local-ca.pem`. Have the service send four bytes, read the same four
bytes back and complete TLS shutdown. Run the existing typed guest from
the repository root.

```sh
./crank-stream tests/fixtures/stream-net-exact.crk --backend interpreter \
  --network --connect 127.0.0.1:8443 --peer 127.0.0.1:8443 \
  --tls-ca local-ca.pem --tls-server-name echo.test --timeout 10
```

For a self-contained loopback test with temporary certificates, run
`python3 -m unittest discover -s tests -p test_stream_tls.py`. The loopback
cases also require the OpenSSL command-line tool.

## Grants and identity

- The launcher checks the numeric destination against `--peer` before
  connecting and checks the connected address before the TLS handshake.
  No system resolver runs. To use a [pinned name](names.md), replace
  `--connect 127.0.0.1:8443` with
  `--connect-name echo.test:8443 --name-record echo.test=127.0.0.1:8443`.
  Keep `--peer` and both TLS options. The names must agree ignoring ASCII case.
- The host reads only the specified PEM bundle for CA trust. Python's
  TLS client context requires TLS 1.2 or newer and verifies the certificate
  chain and DNS subject alternative name. The ASCII server name also supplies
  SNI. The guest receives neither a file grant for the bundle nor a TLS handle.
- A successful handshake starts the guest with plaintext through the usual
  pipes. Use `--network` for `net.take` or omit it for standard streams.
  Supplying neither TLS flag selects plain TCP. Incomplete TLS options are
  refused and a failed handshake never retries in plaintext.

## Lifetime and limits

TCP setup and the handshake share one `--timeout` budget. The guest gets a
fresh session budget covering relay and TLS shutdown. During the session
`--idle-timeout` measures application bytes transferred through TLS.
A successful guest exit initiates TLS shutdown and waits for the peer's
close notification within the remaining budget. Abrupt EOF or a timeout
fails the launch. The host closes the socket and reaps any started guest.

This mode uses the single-threaded POSIX poll relay. Windows, inherited
sockets, listeners, guest-selected endpoints and TCP half-close via
`--request-bytes` are unsupported. Use a framed application protocol.
There is no server mode or client certificate option.
