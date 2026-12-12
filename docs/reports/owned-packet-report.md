# Owned packet report

[The program](../../examples/owned-packet-report.crk) reads a binary capture to EOF
and accepts the same wire format as [packet-report](../../benchmarks/programs/packets/README.md).
A capture contains consecutive frames with no file header, padding or terminator.

| Frame field | Width | Encoding |
| --- | --- | --- |
| Tag | 1 byte | 1, 2 or 3 |
| Payload length | 2 bytes | Unsigned little-endian, 0 through 65,535 |
| Payload | The declared length | Arbitrary bytes |
| Checksum | 1 byte | Sum of the tag, both encoded length bytes and the payload, modulo 256 |

The parser checks each complete frame before copying its payload into a record
that owns the bytes. It starts with a zero-capacity `List(Frame)` and appends
records as it discovers them. The borrowed pass counts payload bytes and tags
and hashes the reconstructed wire bytes in frame order. The consuming pass pops
records from the end and hashes the frames in reverse order. Bytes within each
frame remain in wire order for both passes. Each digest starts at 1 and applies
`digest = (257 * digest + byte) % 65521` for every header, payload and checksum
byte. These digests are noncryptographic.

This example exercises relocation and cleanup. A full list normally tries to
double its capacity, with an exact-minimum retry if the larger allocation
fails. Repeated exact-minimum growth can still relocate a quadratic number of
records in the worst case. Use `with_capacity` when the frame count is known.

## Run

From the repository root, write a five-frame example and run it:

```sh
python3 -c 'import sys; sys.stdout.buffer.write(bytes.fromhex("01 00 00 01 03 02 00 00 ff 04 02 01 00 01 04 01 02 00 10 20 33 02 01 00 aa ad"))' > /tmp/owned-packets.bin
./crank run examples/owned-packet-report.crk < /tmp/owned-packets.bin
```

```text
frames 5 bytes 6 tags 2 2 1 digest 12231 lifo 49532
```

Success prints one line and exits 0. Empty stdin prints
`frames 0 bytes 0 tags 0 0 0 digest 1 lifo 1`.

For direct Wasm, build and run the same input:

```sh
./crank build examples/owned-packet-report.crk --target wasm --wasm-backend direct -o outputs/owned-packets
node runtime/js/wasm-call.mjs outputs/owned-packets < /tmp/owned-packets.bin
```

## Failure behavior

On failure the program prints the first error plus LF to stdout and exits 1.
It prints the summary only after successful validation and consumption. The
input, copied payloads and list storage are released even if an error follows
valid frames.

| Condition, in validation order | Error |
| --- | --- |
| Input read fails | `input read failed` |
| Input allocation fails | `allocation failed` |
| Fewer than three bytes remain for a header | `truncated frame` |
| Tag is outside 1 through 3 | `invalid tag` |
| Payload or checksum is incomplete | `truncated frame` |
| Checksum differs | `checksum mismatch` |
| A payload copy or list growth cannot allocate | `allocation failed` |

To check cleanup after a valid prefix, append one of the following suffixes to
the first two frames `01 00 00 01 03 02 00 00 ff 04`.

| Suffix (hex) | Error |
| --- | --- |
| `02 01` | `truncated frame` |
| `02 02 00 77` | `truncated frame` |
| `02 01 00 77` | `truncated frame` |
| `04 00 00 04` | `invalid tag` |
| `02 01 00 01 05` | `checksum mismatch` |
