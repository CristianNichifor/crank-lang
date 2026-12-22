# HTTP/1.1 chunked body framing

Import `"core:http_chunked"` to decode a body after a separate HTTP parser
has established chunked framing. This module has no socket or allocator
requirements. It leaves header validation to the caller. The existing
[request parser](http.md) continues to reject Transfer-Encoding.

```crk test
import "core:http_chunked" as chunks

test "a chunk split across two reads" {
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
an empty line terminate the message. Extensions, trailers, whitespace in
sizes and bare LF are rejected.

Each successful `feed` returns the number of input bytes consumed, the
number of payload bytes written starting at output offset zero and a
completion flag. On short output, drain the written bytes and pass the
unconsumed input suffix again with fresh space. Even a full buffer can
allow framing to advance. Once `done` is true, preserve any input suffix
for the next message. Check `finish` at EOF after draining pending input.
It reports `Truncated` if framing is incomplete.

Treat payload as provisional until completion. A failed feed can leave
a prefix in the output. Discard the message and reader on error.
A call after failure or completion returns `Inactive`.

For encoding, `write_chunk(mut out, data)` returns the length of one
complete frame. It needs the payload length plus the number of hex digits
in that length plus four bytes. A short buffer returns `OutputTooSmall`
and stays unchanged. Pass an empty payload exactly once at the end to
write the five-byte terminator.
