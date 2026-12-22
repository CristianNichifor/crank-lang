# Bounded HTTP/1.1 request heads

Use `core:http` to parse a complete request head from a caller-owned byte
slice. The parser needs no allocator, connection or host grant. The
[HTTP service](../../applications/crank_http/main.crk) owns the socket
and keeps routing policy separate from framing.

```crk test
import "core:http"

test "route a bounded upload" {
    let head = view("PUT /data HTTP/1.1\r\nHost: local\r\nContent-Length: 42\r\n\r\n")
    let req = try http.request_head(head, 256, 64)
    assert(head[0..req.method_end] == view("PUT"))
    assert(head[req.method_end + 1..req.target_end] == view("/data"))
    assert(req.has_length and req.length == 42)
    assert(!req.close)
}
```

Pass exactly the bytes through the first `\r\n\r\n`, including all four
delimiter bytes. Retain any later bytes for the body or a subsequent request.
For split input, accumulate bytes up to the head limit and scan across chunk
boundaries before calling. The returned offsets are exclusive byte indices
into that same head. Use them before reusing its storage.

`http.Error.HeadLimit` means the input exceeds the second argument.
`http.Error.BodyLimit` means the decimal length exceeds the third argument.
The parser checks each digit before multiplication. A missing length gives
`length == 0` and `has_length == false`. An explicit zero sets
`has_length` to true. Require that flag for routes needing an explicit
length. Read exactly `length` bytes before advancing to the next request.
Check remaining buffer space before adding a length to an offset.

## Supported profile

- Uppercase ASCII letters for the method, a single space, a target beginning
  with `/`, one space and `HTTP/1.1`. The target excludes spaces and
  fragments. It stays in raw form, including any query string.
- Printable ASCII, CRLF lines and field names containing letters, digits
  and hyphens. Names are case insensitive. Values lose outer spaces.
  Tabs and folded lines are rejected.
- Exactly one nonempty Host field and at most one decimal Content-Length.
  The caller is responsible for validating authority and path semantics.
- Each Connection value must be `close` or `keep-alive`, ignoring case.
  Any `close` sets the result flag. Transfer-Encoding, Expect and Upgrade
  are refused. Other fields receive only syntactic checks.

Malformed, incomplete and unsupported heads and trailing bytes give
`http.Error.Invalid`. On framing failure the service closes the connection.
The parser handles neither response heads nor chunked bodies.
