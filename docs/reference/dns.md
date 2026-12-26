# Resolve one granted hostname

Use [core:dns](../../core/dns.crk) when a guest needs numeric addresses
from the operating system. The [example](../../tools/connected_stream/resolve.crk)
requests IPv4 addresses for `Echo.test` and writes each answer on its own
line. A supervisor can grant that lookup with

```sh
python3 tools/connected_stream/resolve.py tools/connected_stream/resolve.crk \
  --backend native --name echo.test --family 4
```

This command uses the system resolver, which may send network queries.
The example needs an entry for `echo.test.` to succeed. To exercise it
offline with mock answers instead, run
`python3 -m unittest discover -s tests -p test_dns.py`.

## Authority and results

The guest needs the `network` effect and the example also uses output.
The dedicated launcher supplies one request through the private network
pipes used by [core:net](net.md). Use `interpreter`, `native`, `wasm` or
`direct-wasm` on POSIX with poll or Windows. Both Wasm routes require Node.
On Windows with Node, ordinary output goes to stderr. There is no WASI
resolver adapter. A network permission alone supplies no resolver.

Call `try dns.resolve(move system, name, family)` with a byte slice and
family 4 or 6. This consumes the Host. Read `addresses[0..count]` of the
returned `dns.Answers` for one to eight distinct `net_address.Address`
values in resolver order. There is no port, TCP connection or permission
to dial. A supervisor that needs a connection must grant a numeric peer
independently in another launch. For pinned records without OS resolution,
see [named TCP destinations](../../tools/connected_stream/names.md).
The [direct stream launcher](../../tools/connected_stream/README.md#resolve-a-direct-connection)
can use the same resolver worker to select a preconnected socket from a
separately granted set of numeric destinations.

The supervisor chooses one ASCII name with the same label rules as
pinned records. Comparison ignores ASCII case. A different family,
subdomain, trailing dot, embedded NUL or malformed request fails before
the resolver runs. The adapter passes the granted name in lowercase with
a final dot to `getaddrinfo` to avoid search suffix expansion. Host resolver
configuration controls aliases, caches and upstream traffic. The grant
restricts the requested name and family, not the resolver's internal queries.

## Bounds and failures

The guest rejects empty or overlong names and unknown families with
`InvalidQuery`. The launcher allows 15 seconds for the request, five
seconds for an isolated lookup worker, then 15 seconds for guest exit.
Compilation, process creation and cleanup can add time. The worker's OS
resolver may allocate the full result list. Only eight distinct addresses
fit the response. No partial result is returned on overflow.

The 256-byte request contains operation 3, family, name length and 253
zero-padded bytes. The 130-byte response contains status, count and eight
16-byte slots. IPv4 uses the first four bytes of each slot. Octets are in
network order. A successful response has status zero. Transport errors
come from `net.Error`. The guest reports `InvalidReply` for malformed
lengths, success counts, IPv4 slot padding or unknown status codes.

| Status | Error | Meaning |
| --- | --- | --- |
| 1 | ConnectionNotGranted | Request refused. The launcher also fails if the guest handles the refusal. |
| 2 | LookupFailed | Resolver or worker failure, mismatched family, scoped address or mapped IPv6 answer |
| 3 | NoAddress | Name unknown or no answer for this family |
| 4 | TooMany | More than eight distinct answers |
| 5 | TimedOut | Worker exceeded the lookup budget and was terminated |
