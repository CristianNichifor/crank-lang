# Reading lines with bounded storage

Import `"core:lines"` to read LF-delimited bytes from a standard input
stream, an open file, `io_source.Memory` or any type implementing `lines.Source`. A source's
`fill` writes into the supplied slice and returns the number of bytes
written. A short read is allowed. Zero means EOF. For raw byte reads,
[caller-owned sources](io-source.md) use the separate
`io_source.Source.read` contract.

`lines.reader(mut allocator, capacity)` allocates one buffer and rejects a
zero capacity with `lines.Error.InvalidLineCapacity`. Each line can contain up to
`capacity - 1` bytes before LF or EOF. The reader returns empty LF-delimited
lines and a final nonempty unterminated line. It drops the LF and retains all
other bytes, including any CR in CRLF.

`lines.next_line(mut reader, mut source)` returns `Line { start, end }`,
`TooLong` or `End`. Pass the current line range to
`lines.line_bytes(ref reader, start, end)` and finish using that slice before
advancing the reader. A `TooLong` result means the reader has discarded one
whole line through its LF or EOF. Call again to resume. The reader buffers
ahead, so continue through the same reader while processing the source.
For in-memory input, `source.used` includes those buffered bytes.
A custom fill that reports more bytes than the available space fails
with `lines.Error.InvalidReadCount` before advancing the end position.
This check accounts for partial lines already in the buffer.

```crk test
import "core:lines"

fn main(host: Host) -> lines.Error!void {
    mut heap = system_allocator()
    mut reader = try lines.reader(mut heap, 5)
    mut streams = move host
    while true {
        match try lines.next_line(mut reader, mut streams.stdin) {
            lines.Next.Line { start, end } {
                let line = lines.line_bytes(ref reader, start, end)
                print(line.len)
            }
            lines.Next.TooLong { print("[skipped]") }
            lines.Next.End { break }
        }
    }
}
```

```input
keep
too long
back
```

```text
4
[skipped]
4
```
