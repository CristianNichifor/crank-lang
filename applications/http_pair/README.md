# A bounded HTTP exchange

Run the client and server together from the repository root on a POSIX host.

```sh
python3 applications/http_pair/run.py --backend native
python3 -m unittest tests.test_http_pair
```

The runner creates a loopback listener and binds the client to a second
ephemeral port. Each [crank-stream](../../tools/connected_stream/README.md)
process gets one descriptor and the exact peer grant. The server also gets
the listener's local grant. The Crank programs use only their input and
output streams. The host limits each session to 30 seconds.

The client sends `Hello Crank!` and checks the full reply before returning
success. The server uppercases ASCII letters in place and preserves every
other byte. The runner prints `Verified HTTP reply: HELLO CRANK!` when both
sides succeed. Other backend choices are `interpreter`, `wasm` and `direct-wasm`.

Both peers encode a head in 128 bytes of caller storage. On receipt they
scan one byte at a time to the blank line, leaving the body on the stream.
The [HTTP parser](../../docs/reference/http.md) checks framing and body
limits. The pair then compares the head with its own encoding to require
the canonical spelling below. See [the shared wire code](wire.crk).

## Wire contract

This pair supports one deliberately narrow HTTP/1.1 exchange per connection.
Each line ends in CRLF. The request starts with `POST /upper HTTP/1.1` and
`Host: crank.local`. The response starts with `HTTP/1.1 200 OK`. Both continue
with `Content-Length: N`, `Connection: close`, a blank line and exactly N body
bytes. Header spelling, spaces and order are fixed. The Host value is a
virtual name and never triggers DNS.

N is a decimal integer from 0 to 1024 without leading zeros. Each program
uses a fixed 1024-byte payload array and reads up to the message boundary
without waiting for EOF. Bytes beyond the message are never processed.
Unexpected headers, chunked bodies, invalid lengths and truncated messages
cause a nonzero exit without sending diagnostic text to the peer. There is
no connection reuse, TLS or authentication. Use this example locally.
