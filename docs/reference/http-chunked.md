# HTTP/1.1 chunked body framing

A service learns from [`http.any_request_head`](http.md) that a body is
chunked. `http.chunked_response_head(head, head_limit)` is for an ordinary
response with a body, and `http.chunked_request_head` for a program that takes
no other requests. Both require one Transfer-Encoding field containing only
`chunked` and reject Content-Length. The response parser also rejects
informational replies, 204, 205 and 304.

The head parser supplies no bound on a decoded body. Set separate chunk
and total limits on the decoder. Neither step needs a socket or allocator.

```crk test
import "core:http"
import "core:http_chunked" as chunks

test "a chunk split across two reads" {
    let head = view("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
    let response = try http.chunked_response_head(head, 128)
    assert_equal(response.status, 200)
    mut reader = chunks.new(8, 32)
    mut body = [4]u8 { repeat 0 }
    let first = try chunks.feed(mut reader, "4\r\nWi", mut body[0..])
    assert(!first.done and first.written == 2)
    let rest = try chunks.feed(mut reader, "ki\r\n0\r\n\r\nGET", mut body[first.written..])
    assert(rest.done and rest.consumed == 9)
    assert(view(body) == view("Wiki"))
    try chunks.finish(ref reader)
}
```

The two arguments to `new` bound each decoded chunk and the entire decoded
body in bytes. A size line contains 1 to 16 hexadecimal digits in either
case followed by CRLF. Each nonempty payload ends in CRLF. A zero size and
an empty line terminate the message. Whitespace beside sizes, bare CR and bare LF
are rejected.

RFC 9112 obliges a recipient to ignore chunk extensions it does not know, and
allows it to drop trailers. `new` refuses both with `InvalidChunk`. A server uses
`dropping_extras(chunk_limit, body_limit, extras_limit)`, which reads and drops
them, also with spaces or tabs before the `;`. White space that anything else
follows, as in `1 2` or before the line end, is refused: others could read
another size. The last argument bounds the bytes of extensions, with that white
space, and trailer fields of one message together, without line ends. One byte
more gives `ExtrasLimit`.
A trailer line needs a field name and a colon, and neither may hold a control
byte other than a tab in its text. Trailers never reach the program.

Each successful `feed` returns the number of input bytes consumed, the
number of payload bytes written starting at output offset zero and a
completion flag. On short output, drain the written bytes and pass the
unconsumed input suffix again with fresh space. Even a full buffer can
allow framing to advance. Once `done` is true, preserve any input suffix
for the next message. Check `finish` at EOF after draining pending input.
It reports `BodyTruncated` if framing is incomplete.

Treat payload as provisional until completion. A failed feed can leave
a prefix in the output. Discard the message and reader on error.
A call after failure or completion returns `ChunkedReaderFinished`.

For encoding, `write_chunk(mut out, data)` returns the length of one
complete frame. It needs the payload length plus the number of hex digits
in that length plus four bytes. A short buffer returns `NoRoomForChunk`
and stays unchanged. Pass an empty payload exactly once at the end to
write the five-byte terminator.
