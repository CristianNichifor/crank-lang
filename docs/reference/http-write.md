# Write a fixed-length HTTP/1.1 head

Use `core:http_write` to prepare a request or response in caller storage.
Send exactly the returned prefix, then the body if one is due. Both writers
include the final blank line. They allocate no heap storage and perform no I/O.

```crk test
import "core:http_write"

test "prepare one exchange" {
    mut head = [128]u8 { repeat 0 }
    let body = view("abc")
    let n = try http_write.request_head("POST", "/upper", "local:8080", body.len, false, mut head)
    assert(head[0..n] == view("POST /upper HTTP/1.1\r\nHost: local:8080\r\nContent-Length: 3\r\n\r\n"))
    let m = try http_write.response_head(200, "OK", 3, true, mut head)
    assert(head[0..m] == view("HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\n"))
}
```

The request method consists of uppercase ASCII letters. The target starts
with a slash and uses visible ASCII bytes except `#`. Supply an already
encoded path and query. The host consists of dot-separated ASCII letters,
digits and interior hyphens, up to 63 bytes per label and 253 bytes in total.
An optional colon introduces a decimal port from 1 to 65535, up to five
digits. IPv6 literals are outside this subset. The host field grants no
network access. See [request parsing](http.md).

Responses accept status codes 100 through 599 except 101 and a printable
ASCII reason phrase, which can be empty. Pass zero for informational
responses and 204, which omit Content-Length, and for 205, which writes
an explicit zero. For 304 and responses to HEAD, supply the representation
length as metadata and send no body. The caller handles method semantics.

## Further fields

`add_field(mut out, used, name, value)` adds one line to a complete head in
`out[0..used]` and returns its new size. The head is complete after each call.

```crk test
import "core:http_write"

test "an answer to a method that is not allowed" {
    mut head = [160]u8 { repeat 0 }
    let methods = view("GET, HEAD")
    mut n = try http_write.response_head(405, "Method Not Allowed", 2, false, mut head)
    n = try http_write.add_field(mut head, n, "Content-Type", "application/json")
    n = try http_write.add_field(mut head, n, "Allow", methods)
    assert(head[0..n] == view("HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 2\r\nContent-Type: application/json\r\nAllow: GET, HEAD\r\n\r\n"))
}
```

The name is a token. The value may hold visible ASCII, spaces, tabs and bytes
above 127, but no other control byte, so it cannot end its line, and no space
or tab at its ends. `Host`, `Connection`, `Content-Length` and
`Transfer-Encoding` belong to the head writers and are refused in any case.
Other names can come twice, as `Set-Cookie` has to. Each refusal is
`Error.InvalidField`, and so is a `used` that is not behind a
blank line. Add all fields before a body follows in the same storage. It works for
requests as well.

## Closing and errors

The head writers write `Connection: close` only when the close argument is
true. All functions report `Error.InvalidField` for unsupported field values and
`Error.NoRoom` for insufficient capacity. Either error leaves all bytes
untouched. A successful call preserves bytes beyond the returned prefix.
