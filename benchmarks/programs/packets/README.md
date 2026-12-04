# Packet report

[The Uni program](../../../examples/packet-report.uni) validates a binary capture on stdin and writes one summary line to stdout. The C, Rust, Go and Zig files implement the same workload using their standard libraries. A capture is a sequence of frames with no file header, padding or terminator.

| Frame field | Width | Encoding |
| --- | --- | --- |
| Tag | 1 byte | 1, 2 or 3 |
| Payload length | 2 bytes | Unsigned little-endian, 0 through 65,535 |
| Payload | Exactly the declared length | Arbitrary bytes |
| Checksum | 1 byte | Sum of the tag, both encoded length bytes and all payload bytes, modulo 256 |

A successful report uses decimal integers and ends with LF. The three tag counts are in numeric order. The byte count includes payloads only. The digest starts at 1. For each byte in the complete wire stream, including each checksum, update it as `digest = (257 * digest + byte) % 65521`. Both checks are noncryptographic.

### Sample

The first frame is empty and has tag 1. The second has tag 3 and payload bytes `00 ff`.

```sh
python3 -c 'import sys; sys.stdout.buffer.write(bytes.fromhex("01 00 00 01 03 02 00 00 ff 04"))' > /tmp/packets.bin
python3 uni.py run examples/packet-report.uni < /tmp/packets.bin
```

```text
frames 2 bytes 2 tags 1 0 1 digest 30396
```

Empty stdin succeeds with `frames 0 bytes 0 tags 0 0 0 digest 1`. Programs read stdin to EOF before parsing, with a 64 MiB input limit. Success exits 0. Failure exits 1 and prints only the first error plus LF to stdout.

| Condition in validation order | Error |
| --- | --- |
| Input read fails | `input read failed` |
| Input exceeds 64 MiB | `allocation failed` |
| Fewer than three bytes remain for a header | `truncated frame` |
| Tag is outside 1 through 3 | `invalid tag` |
| Payload or checksum is incomplete | `truncated frame` |
| Checksum differs | `checksum mismatch` |

Counters and offsets are bounded by the input limit. Before computing a frame end, each parser checks that the remaining input can hold the full frame. Even at maximum payload length, the checksum sum is at most 16,712,190 and the digest intermediate is at most 16,838,895. Both fit unsigned 32-bit arithmetic.

### Run locally

From the repository root, build a port and pipe the same capture into it.

```sh
cc -std=c11 -O2 benchmarks/programs/packets/main.c -o /tmp/packets-c
rustc -O benchmarks/programs/packets/main.rs -o /tmp/packets-rust
go build -o /tmp/packets-go benchmarks/programs/packets/main.go
zig build-exe benchmarks/programs/packets/main.zig -O ReleaseSafe -femit-bin=/tmp/packets-zig
/tmp/packets-c < /tmp/packets.bin
/tmp/packets-rust < /tmp/packets.bin
/tmp/packets-go < /tmp/packets.bin
/tmp/packets-zig < /tmp/packets.bin
python3 -m unittest discover -s tests -p test_packet_program.py -v
```

The Zig port uses the Zig 0.17.1 standard library and ReleaseSafe mode. The interpreter has a configurable step budget. Use a compiled program for large captures.
