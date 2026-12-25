# Find a split HTTP head

Use `core:http_stream` to locate the first CRLF CRLF in a request or
response. Create a reader for each message. Feed only newly received bytes.
The reader tracks the matched prefix across chunks and retains no references
to the input. It allocates no storage and requires no host grants.

```crk test
import "core:http_stream"

test "the final newline and the body arrive together" {
    mut reader = http_stream.new(4096)
    let first = try http_stream.feed(mut reader, "POST / HTTP/1.1\r\nHost: local\r\nContent-Length: 2\r\n\r")
    assert(!first.complete)
    let chunk = view("\n[]")
    let last = try http_stream.feed(mut reader, chunk)
    assert(last.complete)
    assert_equal(last.consumed, 1)
    assert(chunk[last.consumed..] == view("[]"))
    assert_equal(try http_stream.finish(ref reader), first.consumed + 1)
}
```

`consumed` counts bytes from this chunk only. `length(ref reader)` counts
head bytes across all chunks. At completion keep the unconsumed suffix for
the body and any following message. Subsequent calls on this reader consume
zero bytes. The byte limit includes the four-byte delimiter. Its final LF
may occupy the last allowed byte. Reaching the limit without that LF gives
`Error.HeadLimitReached`, which is terminal. At EOF, `finish` returns the complete
length or reports `Error.HeadTruncated` for incomplete input below the limit.

The reader locates a boundary only. Retain the head bytes in caller storage
and [parse the head](http.md) before trusting lengths or reusing the
connection. The [TCP service](../../applications/crank_http/main.crk)
keeps the head and body in one bounded buffer, serves each request and
moves any following bytes to the start.
