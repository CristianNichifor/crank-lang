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

The status is 0 for a page, 3 for an answer other than 2xx or for
a part of a page (206), whose body is written too, and 1 for an error.
**Look at the status before you use the page.** The message of an error goes to standard output as well, behind what
was already written, because a program that has taken the network no longer has its error stream.

It speaks HTTP/1.1, reads bodies with a `Content-Length` or in chunks, and refuses an answer with neither, as
[core:http](../../docs/reference/http.md) does. It follows no redirects, keeps no cookies, unpacks nothing and gives up
after 20 seconds.
