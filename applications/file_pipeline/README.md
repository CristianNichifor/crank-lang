# File pipeline

Count bytes, LF characters, words and the longest word in one file. Words
are runs of bytes separated by ASCII whitespace (space or bytes 9 through
13). Lengths are in bytes. NUL and non-UTF-8 bytes are ordinary word data.

```sh
./crank build applications/file_pipeline/main.crk --target native --threads 2 -o outputs/pipeline
printf 'red green\nblue' > outputs/colors
outputs/pipeline/program outputs/colors
```

```text
bytes 14 lines 1 words 3 longest 5
```

The caller opens the named path through the host's read capability and
fills two reusable 8 KiB buffers in order. With `--wide FILE`, full batches
contain four 8 KiB blocks. Build with `--threads 4` so up to four participants,
including the caller, can scan those blocks concurrently.

```sh
./crank build applications/file_pipeline/main.crk --target native --release --threads 4 -o outputs/pipeline
outputs/pipeline/program --wide outputs/colors
```

Only the CPU scans borrow the buffers. They finish in a task scope before
the next read, and the caller combines their results in file order. A short
read is filled until the block reaches 8 KiB or the stream ends. The default
buffers hold up to 16 KiB, and wide mode holds up to 32 KiB. A pipe may block
until the corresponding batch fills or its writer closes. Both modes emit
their summary after EOF. A lone argument named `--wide` is still a file path.

Each scan keeps the lengths of its first and last unbroken word fragments.
Combining two adjacent results joins those fragments and subtracts one
word when a word crosses the boundary. The merge preserves a prefix or
suffix that covers a whole block. A word can therefore span any number
of batches without allocating space for the word. The caller emits a
single summary after successful processing. Invalid arguments and file
errors produce a diagnostic on stderr and exit status 1.

Use `--threads 1` for a sequential native build. The interpreter and
both Wasm backends use the sequential fallback. The interpreter may
need a higher `--steps` budget for large inputs.

## Native measurements

On one Linux host, release builds read a cached 64 MiB input made from
repeated pseudorandom bytes. The table shows median wall time in
milliseconds over nine interleaved runs per setting, including process
startup. Every run produced the same summary.

| Participants | Previous two blocks | Current default | `--wide` |
| ---: | ---: | ---: | ---: |
| 1 | 140.4 | 143.9 | 162.4 |
| 2 | 192.0 | 191.2 | 137.0 |
| 4 | 174.7 | 191.7 | 141.4 |

In this run, wide batches reduced elapsed time at two and four participants.
Four participants still took slightly longer than two in wide mode, and
wide mode cost more at one participant. For 128-byte inputs, medians across
all settings ranged from 1.10 to 1.28 ms. For 16 KiB, they ranged from 1.22
to 1.59 ms. The two-block default keeps the smaller pipe wait and buffer
limit.

```sh
./crank effects applications/file_pipeline/main.crk
./crank test applications/file_pipeline/main.crk --backend all
python3 -m unittest tests.test_file_pipeline
```
