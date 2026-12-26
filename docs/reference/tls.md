# A TLS client (`libraries/tls`)

**Experimental.** Nobody outside the project has reviewed this library, and its interface may
change. Do not send secrets with it yet. It works only in native builds for Linux on x86-64 and ARM64, over the
OpenSSL 3 of the system; it was tested with 3.0.13 on x86-64. The interpreter, Wasm, macOS and Windows refuse a
program that imports it, at the import (E212).

`libraries/tls` is a library with C, not a part of `core:`. OpenSSL does the cryptography and checks the certificates,
and Crank moves the encrypted bytes over [`core:net`](net.md). It has no server side. [`https_get`](../../applications/https_get/README.md)
is a whole program that uses it.

## Set up

1. Install the package with the link names `libssl.so` and `libcrypto.so`: `libssl-dev` on Debian and Ubuntu.
   Without it a build stops with E824. A computer that only runs the program needs `libssl.so.3` and `libcrypto.so.3`.
2. Copy `libraries/tls` of the Crank repository beside your project. An installed Crank does not have it.
3. Name it `tls` in `crank.toml` and accept its C:

```toml
[package]
name = "app"
allow-c = ["tls"]
allow-unsafe = ["tls"]

[collections]
tls = "../tls"
```

4. Run `crank lock`, then `crank build main.crk --target native`. With a `[permissions]` table, `tls` needs
   `["network", "clock", "extern", "unsafe"]`. Your own code needs the same, because what it calls counts for it too.
5. Run it with [`crank-stream --direct`](../../tools/connected_stream/README.md#hand-over-the-socket-itself), which
   makes the connection. TLS adds no right to connect anywhere.

## Calls

| Call | Result |
| --- | --- |
| `client.client(roots, speaks)` | a `Client`. `roots` is PEM text with the certificates to trust; `speaks` is `Protocols.Http1` or `Protocols.Any` |
| `client.connect(ref tls, name, move socket, ref stop, clock, limit)` | a `Stream` to the server that owns `name` |
| `client.read(mut stream, mut into, ref stop, clock, limit)` | waits for data and gives the number of bytes; 0 is the proper end |
| `client.write_all(mut stream, data, ref stop, clock, limit)` | sends all of `data` |
| `client.finish(mut stream, ref stop, clock, limit)` | tells the server that nothing follows; its answer can still be read |
| `client.discard(move stream)` | closes the socket and frees everything, without a word to the server |
| `client.explain(reason, mut into)` | writes what the `reason` of `Untrusted` means, and gives its length |

`socket` is a `net.GrantedConnection`. `connect` takes it over and closes it when it fails. One `Client` serves any
number of connections. A `Stream` must be ended with `discard` (E331), which fits `defer`. `limit` is a point in time
that holds for the whole call, however slowly the server answers.

```crk
import "core:net"
import "tls:client"

// Send a request, and give the first bytes of the answer.
fn ask(tls: ref client.Client, socket: net.GrantedConnection, request: []u8, into: mut []u8, clock: time.Clock) -> client.Error!usize {
    let stop = net.cancel_signal()
    let limit = time.now(clock) + time.from_seconds(10)
    mut stream = try client.connect(tls, "example.org", move socket, ref stop, clock, limit)
    defer client.discard(move stream)
    try client.write_all(mut stream, request, ref stop, clock, limit)
    return try client.read(mut stream, mut into, ref stop, clock, limit)
}
```

## What is always checked

There is no switch to turn any of this off.

- The certificate leads to one of `roots`, is valid now and is meant for servers. Nothing of the system is trusted
  by itself: `SSL_CERT_FILE`, `SSL_CERT_DIR` and OpenSSL's configuration file are not read. On Debian and Ubuntu
  the usual list is `/etc/ssl/certs/ca-certificates.crt`. A root signs itself: an intermediate certificate alone is not enough.
- The certificate names `name` among its alternative names. The common name does not count. `*` stands for one
  whole part of a name. `name` must be a DNS name, not an address.
- TLS 1.2 or 1.3. TLS 1.2 only with ECDHE and AES-GCM or ChaCha20-Poly1305. No compression, no renegotiation.
- With `Protocols.Http1`, the server agrees to HTTP/1.1 (ALPN).

## Errors

| Error | Meaning |
| --- | --- |
| `BadRoots` | `roots` has no certificate, or damage inside one. A block without a proper `-----BEGIN CERTIFICATE-----` line is skipped |
| `BadName` | `name` is not a DNS name |
| `Untrusted { reason }` | the certificate failed a check; `explain` tells which |
| `WrongName` | the certificate belongs to another server |
| `Refused { alert }` | the server ended the handshake or the stream with this TLS alert |
| `NoCommonProtocol` | the server does not speak HTTP/1.1 |
| `BadProtocol` | what came is not TLS, was changed on the way, or is too old |
| `Truncated` | the connection ended without the server's closing message. **Do not use what came as if it were whole** |
| `Broken` | an earlier call on this stream failed. Only `discard` is left |
| `Finished` | `write_all` after `finish` |
| `WrongVersion`, `LibraryFailed { code }`, `OutOfMemory` | as in [`libraries/crypto`](crypto.md#calls) |
| those of `net.TransferError` | the socket failed, `limit` passed or `stop` was given |

## Limits

- **A certificate that was withdrawn is still accepted.** There is no check with the issuer (OCSP or CRL).
- A name that an authority is forbidden to certify is refused, but not when a certificate covers it with `*`.
- `write_all` does not read meanwhile. A server that sends without end and never reads is stopped only by `limit`.
- No certificates for the client, no resumed sessions, no early data, and no key log for debugging.
- The library is C. A fault in OpenSSL is a fault in your program, so keep the system updated.
