# Bounded HTTP/1.1 request and response heads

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
For chunked messages, choose the [chunked head and body APIs](http-chunked.md)
explicitly. The fixed-length service refuses those messages.

## Responses

Use `response_head` for ordinary requests and `response_to_head` when
the request method was HEAD. Both take the complete response head,
a head byte limit and a limit on the advertised length, including
representation metadata. The [HTTP pair](../../applications/http_pair/README.md)
applies a stricter application contract after parsing.

```crk test
import "core:http"

test "read only the body bytes due on this stream" {
    let head = view("HTTP/1.1 200 OK\r\nContent-Length: 42\r\n\r\n")
    let ordinary = try http.response_head(head, 128, 42)
    assert_equal(ordinary.status, 200)
    assert_equal(ordinary.body_length, 42)
    let metadata = try http.response_to_head(head, 128, 42)
    assert(metadata.has_length and metadata.length == 42)
    assert_equal(metadata.body_length, 0)
}
```

The status line requires `HTTP/1.1`, one space, a three-digit code from
100 through 599, one space and a printable ASCII reason phrase which may
be empty. Field syntax and connection handling follow the request
profile above. Host is optional. Read exactly `body_length` bytes before
moving on. The `length` field holds the advertised Content-Length, or
zero if absent. Check `has_length` to distinguish an explicit zero.

| Reply | Content-Length | Body bytes |
| --- | --- | --- |
| 1xx except 101 | Forbidden | Zero. Expect another head and cap the number of interim replies. |
| 204 | Forbidden | Zero |
| 304 or remaining replies to HEAD | Optional metadata | Zero |
| 205 for an ordinary request | Required zero | Zero |
| Other ordinary replies | Required | Advertised length |

A close-delimited body, status 101 and protocol upgrades are unsupported.
Do not use these functions for CONNECT tunnels. A successful parse
does not imply a successful status. Check the code before consuming
a payload and close after a response carrying `Connection: close`.
