# Binary messages on a stream

Use `core:framing` when both ends agree to prefix each payload with its
length in bytes as an unsigned 32-bit big-endian integer. A stream read
can split a header or payload, or the next message can already be waiting.
The reader loops on short reads and consumes exactly one message.
It uses caller storage and the rights of the supplied `host.Stream`.

```crk test no-run
import "core:framing"
import "core:host"
import "core:option"

fn main(system: host.Host) -> framing.Error!void {
    mut block = [4096]u8 { repeat 0 }
    while true {
        match try framing.read(system.stdin, mut block) {
            option.Option.None { break }
            option.Option.Some(n) { try framing.write(system.stdout, block[0..n]) }
        }
    }
}
```

Clean EOF before a header gives `None`. An empty message gives `Some(0)`.
EOF inside a header or payload gives `FrameTruncated` and the buffer can hold a
partial payload. If the declared length exceeds the buffer, `FrameTooLarge`
leaves the payload unread. End the exchange on these errors. After a
failed write the peer may have received a prefix, so retrying can corrupt
the stream. Keep one writer for each stream for the whole message.

`framing.header(size)` and `framing.length(bytes)` convert between a
`u32` and its four wire bytes. A stream of length-prefixed messages
carries no additional network or file authority. In the interpreter,
ordinary `crank run` sends bytes immediately. The 64 KiB output budget
still applies and `--json` captures the transcript until exit.

Use `framing.skip(input, mut scratch, limit)` to discard one message without
storing the whole payload. For example, a seven-byte scratch buffer can
skip a 1,024-byte payload with a limit of 1,024. The call returns the
number of payload bytes skipped in `Some`, or `None` at clean EOF. It leaves
the next header untouched. The limit applies to the declared payload size.
An oversized message gives `FrameTooLarge`. A nonempty message within the limit
needs at least one byte of scratch space or the call gives `FrameNeedsScratch`.
Both errors consume just the header. End the exchange on either error.
