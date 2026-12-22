# Split a response without losing the next message

A socket read can end halfway through a header or return a body and the next
response together. Keep the bytes in caller storage. Feed the scanner only
the new input. The scanner reports how much of that input belongs to the head.
Parse the complete head before deciding how many body bytes to consume.

This example receives two replies in one buffer. The first is a reply to
`HEAD`. Its length describes the representation, so the second reply starts
immediately after the first blank line. The final body is three arbitrary
bytes. One of them is zero.

```crk test
import "core:http"
import "core:http_stream"
import "core:http_write"

test "replay every split of two responses" {
    mut wire = [192]u8 { repeat 0 }
    let first = try http_write.response_head(200, "OK", 123, false, mut wire[0..])
    let second = try http_write.response_head(200, "OK", 3, true, mut wire[first..])
    let start = first + second
    wire[start] = 65
    wire[start + 1] = 0
    wire[start + 2] = 66
    let received = wire[0..start + 3]

    mut split: usize = 0
    while split <= received.len {
        mut reader = http_stream.new(first)
        let a = try http_stream.feed(mut reader, received[0..split])
        let b = try http_stream.feed(mut reader, received[split..])
        assert(b.complete)
        assert_equal(a.consumed + b.consumed, first)
        assert_equal(try http_stream.finish(ref reader), first)
        split += 1
    }

    let head = try http.response_to_head(received[0..first], first, 123)
    assert_equal(head.length, 123)
    assert_equal(head.body_length, 0)
    let next = first + head.body_length

    mut following = http_stream.new(second)
    let progress = try http_stream.feed(mut following, received[next..])
    assert(progress.complete)
    let body = next + progress.consumed
    let reply = try http.response_head(received[next..body], second, 3)
    assert(reply.close)
    assert_equal(received.len - body, reply.body_length)
    assert_equal(received[body + 1], 0)
}
```

The example keeps both replies for replay. A streaming consumer can release
a head after using its offsets. If the read contains extra bytes, keep them
for the body or a fresh scanner. If the peer closes first, call
`http_stream.finish` to distinguish a complete head from a truncated one.
For a fixed-length body, count the bytes separately and reject early EOF.

Run the [loopback pair](../../applications/http_pair/README.md) to exercise
the client and server over granted streams.
