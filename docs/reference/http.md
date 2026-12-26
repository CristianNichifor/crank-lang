# Bounded HTTP/1.1 request and response heads

Use `core:http` to parse a complete head from a caller-owned byte slice.
The parser needs no allocator, connection or host grant. A service calls
`any_request_head`, which takes the requests of RFC 9110 and RFC 9112 except
those [refused below](#what-is-refused-and-why) and tells how the body is framed.

```crk test
import "core:http"

test "route an upload whose target names the host" {
    let head = view("PUT http://local/data?v=2 HTTP/1.1\r\nHost: local\r\nContent-Length: 42\r\n\r\n")
    let limits = http.Limits { head: 4096, target: 1024, fields: 64, body: 4096 }
    let req = try http.any_request_head(head, limits)
    assert(head[req.method.start..req.method.end] == view("PUT"))
    assert(head[req.path.start..req.path.end] == view("/data"))
    assert(head[req.query.start..req.query.end] == view("v=2"))
    match req.framing {
        http.Framing.Length(n) { assert_equal(n, 42) }
        http.Framing.None { assert(false) }
        http.Framing.Chunked { assert(false) }
    }
    assert(!req.close and !req.expect_continue)
}

test "choose the status of a refusal" {
    let head = view("GET / HTTP/2.0\r\n\r\n")
    let limits = http.Limits { head: 4096, target: 1024, fields: 64, body: 4096 }
    let req = http.any_request_head(head, limits) catch |why| {
        assert_equal(http.refusal_status(why), 505)
        return
    }
    assert(false)
}
```

Pass exactly the bytes through the first `\r\n\r\n`, including all four
delimiter bytes; [http_stream](http-stream.md) finds them in split input. Keep
any later bytes for the body or the next request. Each `Span` holds a start and
an exclusive end in that same head. Use them before reusing its storage.

| Field | Meaning |
| --- | --- |
| `method`, `target` | As sent. Methods are case sensitive, so `get` is not `GET`. |
| `path`, `query` | The target without its host, split at the first `?`. `path` is `/` where a target with a host has none, and `*` for `OPTIONS *`. Nothing is decoded. |
| `host` | The host and port of the target if it has them, else of the Host field. Empty only for HTTP/1.0 without one. |
| `framing` | `None`, `Length(n)` or `Chunked`. Read the body in that way before the next request. Give a chunked body its own limits in the [decoder](http-chunked.md). |
| `close` | The client asked for it, or speaks HTTP/1.0. |
| `expect_continue` | The client waits for `HTTP/1.1 100 Continue` before it sends the body. Send it, or answer at once and close. |
| `http_1_0` | Send neither a chunked answer nor an informational one. |

Two checks are left to the caller. A target with `https://` must be refused
unless the connection is secured or comes from a trusted gateway (RFC 9110,
7.4). `OPTIONS http://host` without a path asks about the whole server, as `*`
does (RFC 9112, 3.2.4), but its `path` is `/`. Both show in `target`.

## Refusals

After any error the start of the next request is unknown: answer and close.
`refusal_status(why)` gives the status. The request line is judged before the
fields. Among the fields, what is malformed or ambiguous gives `InvalidHead` even
if something else is too large or unsupported.

| Error | Status | Cause |
| --- | --- | --- |
| `InvalidHead` | 400 | Malformed or ambiguous head, bytes behind it, or an incomplete one |
| `HeadLimit` | 431 | More bytes than `head`, or more field lines than `fields` |
| `TargetLimit` | 414 | A longer target than `target`. Keep it well below the head limit, or the scanner stops first. |
| `BodyLimit` | 413 | A declared length above `body` |
| `UnsupportedMethod` | 501 | CONNECT |
| `UnsupportedVersion` | 505 | A major version other than 1 |
| `UnsupportedCoding` | 501 | A transfer coding before `chunked` |
| `UnsupportedExpectation` | 417 | An expectation other than `100-continue` |

## What is accepted

- One empty line before the request line.
- Any token as the method and as a field name. A target of visible ASCII
  without `#` that begins with `/`, `http://` or `https://`, or `*` for OPTIONS.
- HTTP/1.0 with or without Host. Minor versions above 1 count as 1.1.
- Tabs and bytes above 127 inside field values. Outer spaces and tabs are no
  part of a value.
- Several options and several fields for Connection. Unknown options, Upgrade,
  Trailer and all other fields are left alone.

## What is refused, and why

These forms are read in different ways by different servers, so a proxy in
front could see another request than this parser (request smuggling):

- Content-Length beside Transfer-Encoding, a second field of either, a list of
  lengths, a sign, and Transfer-Encoding in HTTP/1.0.
- `chunked` that is repeated, not last, or has parameters; empty codings; a tab
  in the value of Content-Length or Transfer-Encoding.
- CR or LF alone, NUL and other control bytes, white space before a colon or
  before the first field, and folded lines.
- No Host in HTTP/1.1, two of them in any version, a Host that is not a
  host with an optional port, and user information in the target. Brackets hold
  an IPv6 address that `net_address.parse_ipv6` takes. The form of later versions, `[v1.a]`, is refused.

RFC 9112 allows a recipient to repair some of them. This one does not.

## Requests of one framing

`request_head(head, head_limit, body_limit)` is for a program that serves only
declared lengths, such as one behind a known client. Its `Request` has
`method_end` and `target_end`, `length`, `has_length` and `close`. The grammar
is the same, but what the record cannot express is refused: a chunked body
(`UnsupportedCoding`), `100-continue` (`UnsupportedExpectation`), and a target
with a host, `*` or a leading empty line (`InvalidHead`). An explicit zero sets
`has_length`. HTTP/1.0 only shows as `close`, so a program that sends chunked
answers needs `any_request_head`. `chunked_request_head` is its counterpart for chunked bodies.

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
be empty. Field syntax, Connection and the rules for framing follow the
requests above. Host and Expect mean nothing here. Read exactly `body_length` bytes before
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
`response_head` answers a chunked reply with `UnsupportedCoding`.
Do not use these functions for CONNECT tunnels. A successful parse
does not imply a successful status. Check the code before consuming
a payload and close after a response carrying `Connection: close`.
