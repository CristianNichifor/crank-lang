# Binary stream framing

Run `./crank test benchmarks/framing/main.crk --backend all`. The
`verify` export encodes a message length, decodes it, then adds the length
and final wire byte to a checksum. The checksum for 256 rounds is 65280.
Only the header codec is timed. The live stream test exercises the same
codec on multiple messages without closing the writer.
