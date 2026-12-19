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
EOF inside a header or payload gives `Truncated` and the buffer can hold a
partial payload. If the declared length exceeds the buffer, `TooLarge`
leaves the payload unread. End the exchange on these errors. After a
failed write the peer may have received a prefix, so retrying can corrupt
the stream. Keep one writer for each stream for the whole message.

`framing.header(size)` and `framing.length(bytes)` convert between a
`u32` and its four wire bytes. A stream of length-prefixed messages
carries no additional network or file authority. In the interpreter,
ordinary `crank run` sends bytes immediately. The 64 KiB output budget
still applies and `--json` captures the transcript until exit.
