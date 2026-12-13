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
