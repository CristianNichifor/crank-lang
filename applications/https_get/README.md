# HTTPS get

Fetches one page over HTTPS and writes it to standard output, with the experimental
[TLS client](../../docs/reference/tls.md). Linux only. It needs `libssl-dev` to build.
For this example, set `allowed_ipv4_cidr` to the IPv4 address or range from your
trusted destination configuration for `example.com`.

```sh
./crank-stream --direct --resolve example.com:443 --allow-address "$allowed_ipv4_cidr" \
    --resolve-attempts 2 --timeout 30 --clock --files /etc/ssl/certs --allow-c tls \
    applications/https_get/main.crk -- / ca-certificates.crt
```

The [launcher](../../tools/connected_stream/README.md#resolve-a-direct-connection)
looks up the requested name and tries up to two permitted addresses. It passes
the original name to the client for TLS certificate checks. After `--`, supply
the HTTP target and the certificate bundle relative to `--files`.

If you already have a numeric endpoint, use `--connect` and give the certificate
name as the first argument after `--`. For example, a local TLS service with
a certificate for `echo.test` and its CA bundle in `./certs/root.pem` can use

```sh
./crank-stream --direct --connect 127.0.0.1:8443 --clock --files ./certs --allow-c tls \
    applications/https_get/main.crk -- echo.test / root.pem
```

The loopback test exercises the resolver command with controlled answers and a
local TLS certificate.

```sh
python3 -m unittest tests.test_tls.ClientTests.test_the_example_resolves_a_granted_name
```

The response body streams to standard output as bytes arrive. Diagnostics go to
standard error. Check the exit status before using the bytes, since a transfer
error may leave an incomplete body on standard output.

| Status | Meaning |
| --- | --- |
| 0 | Complete 2xx response other than 206 |
| 1 | Argument, lookup, TCP, TLS, HTTP framing, timeout, or local I/O error |
| 3 | Complete response outside 2xx |
| 4 | Complete HTTP 206 Partial Content response |

Responses with status 3 or 4 also stream their bodies to standard output. For a
complete download to a file, add `--output FILE` before `--`. The launcher writes
the body to a temporary file beside the requested path and publishes it only on
status 0. Existing files are replaced atomically. If the path was absent, it
remains absent on a failed transfer. Relative output paths start from the shell's
working directory, independently of `--files`.

It speaks HTTP/1.1 and reads bodies framed by a `Content-Length` or chunked
transfer coding, as [core:http](../../docs/reference/http.md) does. It follows
no redirects, keeps no cookies, unpacks nothing and has a 20-second deadline for
TLS and HTTP I/O. With `--resolve`, the launcher's `--timeout` covers the lookup,
TCP attempts and guest run together. With `--connect`, TCP and the guest each get
a separate budget.
