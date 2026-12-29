# One Zstandard frame from two borrowed slices

This Linux example compresses up to 65,536 bytes from standard input.
Pass `-d` to decode a single standard Zstandard frame of at most 66,000
bytes into at most 65,536 bytes. It rejects trailing bytes, concatenated
frames and skippable frames. The program waits for EOF before writing.
Use a streaming codec for larger inputs.

## Build and round trip

Use Clang and the development files for [libzstd 1.4 or newer](https://github.com/facebook/zstd/blob/v1.5.5/lib/zstd.h)
(`libzstd-dev` on Ubuntu). From the repository root, run these commands.

```sh
mkdir -p outputs/zstd
clang -std=c11 -fPIC -c examples/native-c-zstd/adapter.c -o outputs/zstd/adapter.o
./crank build examples/native-c-zstd/main.crk --target native --native-artifact exe \
  --foreign-object outputs/zstd/adapter.o --foreign-header examples/native-c-zstd/adapter.h \
  --link-library zstd -o outputs/zstd/bin
printf 'Crank\n' > outputs/zstd/input
outputs/zstd/bin/program < outputs/zstd/input > outputs/zstd/frame.zst
outputs/zstd/bin/program -d < outputs/zstd/frame.zst > outputs/zstd/restored
cmp outputs/zstd/input outputs/zstd/restored
```

## Boundary and cleanup

[The Crank code](main.crk) lends the input and output buffers to a single
call. The compiler checks the two slice signatures against [adapter.h](adapter.h).
Each slice becomes a pointer and a byte count. [The adapter](adapter.c)
creates a codec context, uses it once and releases it even on a codec
error. Crank checks the returned count before writing the successful prefix.
Input or codec errors produce no output bytes. A stream write can fail
after some bytes have been accepted.

Crank owns the buffers and releases them on return or error. The byte limits
apply to the input and output. The library manages its own working memory.
The optional [native test](../../tests/test_native_zstd.py) exercises binary
round trips, invalid input and both size boundaries.
