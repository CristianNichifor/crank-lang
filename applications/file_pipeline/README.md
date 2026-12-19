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
fills two reusable 8 KiB buffers in order. Only the CPU scans borrow the
buffers. They run in a task scope, so both scans finish before the next
read. A final unpaired block runs on the caller. A pipe may block until
the next pair of buffers fills or its writer closes.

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

```sh
./crank effects applications/file_pipeline/main.crk
./crank test applications/file_pipeline/main.crk --backend all
python3 -m unittest tests.test_file_pipeline
```
