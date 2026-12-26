# HTTPS get

Fetches one page over HTTPS and writes it to standard output, with the experimental
[TLS client](../../docs/reference/tls.md). Linux only. It needs `libssl-dev` to build.

```sh
address=$(getent ahostsv4 example.com | awk 'NR == 1 { print $1 }')
./crank-stream --direct --connect "$address:443" --clock --files /etc/ssl/certs --allow-c tls \
    applications/https_get/main.crk -- example.com / ca-certificates.crt
```

The launcher connects, and to nothing but the address you type: Crank has no name lookup, so the first line finds it. After `--` come the name of the server, the target, and the file with the
certificates to trust, inside the folder of `--files`. The address is not trusted: a server without a certificate for
the name is refused.

The response body streams to standard output as bytes arrive. Diagnostics go to
standard error. Check the exit status before using the bytes, since a transfer
error may leave an incomplete body on standard output.

| Status | Meaning |
| --- | --- |
| 0 | Complete 2xx response other than 206 |
| 1 | Argument, TLS, HTTP framing, timeout, or local I/O error |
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
TLS and HTTP I/O. The launcher also applies `--timeout` to its connect and guest
run phases.
