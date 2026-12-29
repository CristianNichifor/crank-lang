# Reading from a caller-owned source

Import `"core:io_source"` to read bytes from a readable `host.Stream`, an
open `host.FileAccess` or a slice in memory. Give `io_source.read_once`
exclusive access to the source and a destination slice. It returns the
number of bytes copied into the beginning of that slice. A count larger
than the supplied slice fails with `io_source.Error.InvalidReadCount`.
The source is called once, even for an empty slice.

## Read until EOF

Use a nonempty destination. A positive count can be smaller than its
length even when more input will arrive. Process only the returned prefix,
then read again. A zero count on a nonempty request means EOF.

```crk test
import "core:io_source"

fn spaces(comptime S: Type, source: mut S) -> io_source.Error!u64 where S: io_source.Source {
    mut chunk = [4]u8 { repeat 0 }
    mut total: u64 = 0
    while true {
        let count = try io_source.read_once(mut source, mut chunk)
        if count == 0 { return total }
        for byte in chunk[0..count] {
            if byte == ' ' { total += 1 }
        }
    }
}

fn main(system: Host) -> io_source.Error!void {
    mut input = io_source.Memory { data: "one two three", used: 0 }
    print(try spaces(mut input))
    mut streams = move system
    print(try spaces(mut streams.stdin))
}
```

```input
red blue
```

```text
2
1
```

`spaces` reuses one scratch array. Each read may overwrite the previous
prefix, so finish using it before the next call. The built-in sources
allocate no buffer and do not read ahead. A host read can block or fail.
`io_source.Error` includes the errors of `core:io` and `core:fs`. The
stream adapter calls `io.read`, which checks read permission even for an
empty destination. The file adapter calls `fs.read` at the current file
position. Both leave the handle with the caller. For an
input file, arrange cleanup with `defer fs.discard(move file)` after opening
it, then call `try spaces(mut file)`.

## Resume in memory

`io_source.Memory` borrows the bytes in `data`. To borrow a named array,
write `data: bytes[0..]`. The `used` field counts
bytes already consumed. A read copies at most the remaining bytes and
advances `used` by the returned count. At or beyond the end it returns zero.

```crk test
import "core:io_source"

test "resume after a two-byte header" {
    mut source = io_source.Memory { data: "ABx", used: 2 }
    mut scratch = [2]u8 { 0, 0 }
    let count = try io_source.read_once(mut source, mut scratch)
    assert_equal(count, 1)
    assert_equal(scratch[0], 'x')
    assert_equal(source.used, 3)
    assert_equal(try io_source.read_once(mut source, mut scratch), 0)
}
```

A custom source implements `io_source.Source.read` with result
`io_source.Error!usize`. Return at most the destination length. For a
nonempty request, report an error if no progress is possible before EOF.
Calling `Source.read` directly leaves count validation to the caller.
Use `read_once` before using the count as a slice bound.

Use [a sink](io-sink.md) to write bytes. For LF-delimited input,
[the bounded line reader](lines.md) uses its own `lines.Source.fill`
contract and accepts `io_source.Memory` directly. For a callback that consumes successive chunks, see
[`core:io_chunks`](../../core/io_chunks.crk).
