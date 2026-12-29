# gzip tool

```sh
./crank build applications/gzip_tool/main.crk --target native --release -o outputs/gzip-tool
outputs/gzip-tool/program compress notes.txt notes.txt.gz
outputs/gzip-tool/program expand notes.txt.gz notes.txt
```

Compresses and expands gzip files (RFC 1952) with deflate data (RFC 1951). It is written from
these two specifications. Memory does not grow with the file: about 2 MB for a file of any size.

## Usage

```text
gzip_tool compress [--level 0..3] [IN [OUT]]
gzip_tool expand   [--limit SIZE] [IN [OUT]]
gzip_tool test     [--limit SIZE] FILE...
gzip_tool list     [--limit SIZE] FILE...
```

Without `IN` and `OUT`, or with `-`, standard input and output are meant. `IN` is never deleted.

| Level | What it does |
| --- | --- |
| 0 | stores the content as it is |
| 1 | takes the first repetition that it finds |
| 2 | looks at more places, and at the next byte before it takes one; the default |
| 3 | as 2, with many more places |

`list` expands each file to check it, and prints for every member the size in the file, the size of the content, the CRC-32, the
file and the name in the header. `test` prints nothing when all is well.

`--limit` is the most that all members of a file together may expand to, 1 GiB unless it says something else. A small file can
expand to a thousand times its size. `K`, `M`, `G` and `T` mean 1024 bytes and so on.

The status is 0, or 1 when a file is damaged or larger than the limit, or 2 when the tool could not
read or write a file. Damage is said with the byte of the file, counted from 0, where it was found:

```text
gzip_tool: notes.txt.gz: byte 4711: the checksum of the content is wrong
```

`OUT` is written as `OUT.part`. The tool refuses an existing `OUT.part` or a directory at `OUT`.
If the stage already exists, the diagnostic names `OUT.part`. Write, sync, close and
rename failures name `OUT`. Input errors and damage name the source.
The tool opens a named input before creating `OUT.part` so a missing input that names the
temporary file still produces a read error. It syncs and closes the completed file before
renaming it over `OUT` (`dir.Publication.FileOnly`).
Damage or a write, sync, close or rename failure leaves the old `OUT` in place. The tool reports the
first error and tries to remove its temporary file. A failed cleanup or interrupted run can leave
`OUT.part` for you to remove. The tool does not sync the parent directory, so the new name may
be lost on power failure. Standard output may already contain the bytes before a damaged block.

## Limits

- The header of a new file has no name and no time, so the same content always gives the same file.
- The time of a file, its rights and its owner are not kept.
- Dictionaries, the zlib format (RFC 1950) and methods other than deflate are not there.

Compression and expansion read files or standard input through
`core:io_source.Source`. Both reuse a 64 KiB buffer with `core:io_chunks`.
On each refill, [`io_source.read_once`](../../docs/reference/io-source.md)
rejects a count larger than the buffer before the codec sees that chunk.
Each output chunk goes through [`io_sink.write_all_counted`](../../docs/reference/io-sink.md)
to a borrowed file or standard output. The tool still owns the file and
syncs and closes it before renaming it. A write failure stops the codec
immediately, so a later damaged member cannot replace the I/O diagnostic.
If any output bytes were confirmed for the current input before a write
failed, the diagnostic includes their count. A failed call can have written
additional bytes. For a named destination the count describes the temporary
file, which the tool tries to remove. For example, a failed write just after
a successful gzip header yields `gzip_tool: out: 10 bytes confirmed: file write failed`.

`list` and `test` continue with the next file after a damaged or unreadable
input. If a listing or diagnostic write fails, the tool stops before opening
the next input and exits with status 2.

The Linux file test compresses and expands 4 MiB and
40 MiB inputs at level zero under the same 24 MiB address-space limit.
It compares the restored bytes to the originals. The limit covers the
whole tool process, including the codec and runtime.

## How it is made

| File | Content |
| --- | --- |
| `codec/inflate.crk`, `codec/deflate.crk` | the two directions of deflate, in pieces of any size, without a host |
| `codec/reader.crk`, `codec/writer.crk` | the gzip format around them |
| `codec/codes.crk`, `codec/huffman.crk` | tables that read a prefix code, and the lengths of a new one |
| `codec/bits.crk`, `codec/checksum.crk`, `codec/damage.crk` | bits of the input, CRC-32, what can be wrong |

`crank.toml` gives `codec/` no permission at all: the code that takes untrusted bytes apart cannot reach a file.

```sh
python3 -m unittest tests.test_gzip_tool
./crank test --backend native applications/gzip_tool/checks.crk
```

The interpreter needs `--steps 400000000` and nine minutes for all tests in `checks.crk`.
