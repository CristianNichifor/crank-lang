# UTF-8 validation

`core.utf8.validate(bytes: []u8) -> utf8.Error!void` checks whether a read-only byte slice
is valid UTF-8. It performs no allocation or I/O and leaves the input unchanged.
Empty input, ASCII NUL, the UTF-8 BOM, and Unicode noncharacters are accepted.
Malformed sequences, including truncation, overlong encodings, surrogates, and
values above U+10FFFF, fail with `InvalidUtf8` (`invalid UTF-8`).

[The echo example](../../examples/utf8-echo.crk) reads stdin into a single owned
byte buffer. It validates the whole buffer before writing any input bytes. On
success it echoes exactly the bytes received, adds no newline, and exits 0.
Empty input therefore emits nothing. On invalid input it prints only
`invalid UTF-8` followed by LF and exits 1. Input, allocation, and output
failures retain the usual I/O errors.

## Read and append one character

`utf8.decode(data, at)` gives the character at a position of any `[]u8` with its
size, `utf8.next(data, at)` the position after it, and `utf8.append(mut out, value)`
appends one to a `Buffer(u8)`. This copies a text and puts U+FFFD where it is broken, as
Python's `errors="replace"` does:

```crk test
import "base:mem"
import "core:utf8"

fn repaired(raw: []u8) -> mem.Error!Buffer(u8) {
    mut heap = system_allocator()
    mut text = try buffer.reserve(u8, mut heap, raw.len)
    mut at: usize = 0
    while at < raw.len {
        let found = utf8.decode(raw, at) catch utf8.Scalar { value: 0xfffd, size: 0 }
        try utf8.append(mut text, found.value)
        at = utf8.next(raw, at)
    }
    return move text
}

test "broken bytes become one mark" {
    let text = try repaired([5]u8 { 'a', 0xe2, 0x82, 'b', 0xff })
    assert_equal(text, "a\ufffdb\ufffd")
}
```

- `next` after a failed `decode` passes all bytes that could have begun a
  character, here `e2 82`, or one byte.
- `append` writes U+FFFD for a surrogate or a value above U+10FFFF.
- `decode` and `next` trap when the position is not inside the data.

A text that should be valid is checked faster as a whole, with `validate`.

## Run

From the repository root, echo a valid input containing a BOM, a NUL byte, and
two-, three-, and four-byte sequences:

```sh
python3 -c 'import sys; sys.stdout.buffer.write(bytes.fromhex("ef bb bf 48 00 c2 a2 e2 82 ac f0 9f 98 80 f4 8f bf bf"))' > /tmp/utf8-example.bin
./crank run examples/utf8-echo.crk < /tmp/utf8-example.bin | od -An -v -tx1
```

The output bytes are:

```text
ef bb bf 48 00 c2 a2 e2 82 ac f0 9f 98 80 f4 8f bf bf
```

A valid prefix followed by an incomplete sequence produces only the error:

```sh
python3 -c 'import sys; sys.stdout.buffer.write(bytes.fromhex("41 00 e2 82"))' | ./crank run examples/utf8-echo.crk
```

For direct Wasm, run the same input through the byte I/O host:

```sh
./crank build examples/utf8-echo.crk --target wasm --wasm-backend direct -o outputs/utf8-echo
node runtime/js/wasm-call.mjs outputs/utf8-echo < /tmp/utf8-example.bin | od -An -v -tx1
```

## Validate a stream and count scalar values

[The counting example](../../examples/utf8-count.crk) reads stdin in blocks
of at most 512 bytes. It prints a count only after the last block passes
validation. Each Unicode scalar counts once, including a BOM or a NUL.
A combining character counts separately from the character before it.

`core:utf8_stream` visits each byte once, allocates nothing and retains
no input. A chunk can be empty or end anywhere in a scalar. After the last
read, call `finish` to detect a truncated final sequence.

```crk test
import "core:utf8_stream"

test "count a scalar split across reads" {
    mut state = utf8_stream.new()
    try utf8_stream.feed(mut state, [2]u8 {65, 226})
    assert_equal(utf8_stream.valid_bytes(state), 1)
    try utf8_stream.feed(mut state, [2]u8 {130, 172})
    assert_equal(utf8_stream.valid_bytes(state), 4)
    assert_equal(try utf8_stream.finish(state), 2)
}
```

- `valid_bytes` gives the length in bytes of the complete valid prefix.
  On error this is the zero-based byte offset where the malformed sequence
  began, even if its lead byte was in a previous chunk.
- `feed` returns `utf8_stream.Error.InvalidUtf8` on malformed input.
  Further calls to `feed` or `finish` keep failing until you start a new
  validator. If the total byte count including an unfinished scalar would
  exceed the maximum `u64`, `feed` returns `StreamTooLong` before consuming
  any part of that chunk.
- `finish` returns `utf8.Error!u64`. It reads the current state without
  changing it. If the only issue is truncation, you can still feed the
  missing bytes and call `finish` again.
