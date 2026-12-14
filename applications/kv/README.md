# Key-value store

Keeps keys and their values in one file, which is whole again after a crash at any
moment. The same program runs native and as a WebAssembly module.

```sh
./crank build applications/kv/main.crk --release --target native -o outputs/kv
cd applications/kv/sample
../../../outputs/kv/program plants.kv list

cd ../../..
./crank build applications/kv/main.crk --target wasm --wasi --wasm-backend direct -o outputs/kv-wasi
wasmtime run --dir=applications/kv/sample::. outputs/kv-wasi/module.wasm plants.kv list
```

Both print `sample.txt`:

```text
rose
tulip
```

## Usage

```text
kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch
```

| Command | What it does |
| --- | --- |
| `get` | prints the value and a new line |
| `set` | stores the value; the first `set` makes the file |
| `delete` | removes the key |
| `list` | prints the keys, sorted by their bytes |
| `compact` | writes the file again with the last value of each key alone |
| `batch` | reads `get KEY`, `set KEY VALUE` and `delete KEY` from standard input, one on each line |

`FILE` is in the working directory or beneath it. A key is 1 to 255 bytes of UTF-8
without spaces and control characters, a value at most 1048576 bytes, and the file at
most 64 MiB. The status is 0, or 1 when a key is not there, or 2 when the program stopped,
with the reason on standard error.

## The file

The file starts with `crank-kv 1` and a new line. Then one record follows another, and the
last one of a key counts. Numbers are 32 bits, lowest byte first.

| Bytes | Content |
| --- | --- |
| 4 | CRC-32 of the next 12 bytes |
| 4 | length of the key, plus 2^31 for a delete |
| 4 | length of the value |
| 4 | CRC-32 of the key and the value |
| | the key, the value |

## What a crash can do

A change only adds bytes at the end and is synced before the program ends with status 0.

| Found at the end of the file | What it is | What happens |
| --- | --- | --- |
| a record that the file is too short for | a write that did not finish | It does not count. The next writer removes it and says so. |
| only zeros | a file system that made the file longer before it wrote the data | the same |
| a whole record, or anything before the last one, whose CRC-32 is wrong | damage | Every command stops with status 2 and changes nothing. |

- `compact` and the removal of an unfinished write go through `dir.replace_file`: the
  old file or the new one is there at every moment. A crash can leave a
  `.crank-XXXXXXXX.tmp` beside it, which may be deleted.
- A batch is synced once, at its end. A crash keeps some first part of it.
- A file cut exactly between two records cannot be told from an older one.
- A crash that leaves the last record with its full length and a part of its data
  counts as damage, because it cannot be told from a disk that lost a finished write.

## Two programs at once

A writer makes `FILE.lock` and deletes it at its end. While it is there, another writer
stops with status 2. A killed writer leaves it behind, and then it must be deleted by hand.
Readers need no lock: they see the store as it was at some moment, because the file only grows
and `compact` puts a new one in its place.

## What it may do

| Guard | What it stops |
| --- | --- |
| `[permissions]` in `crank.toml` | `log/`, which takes the untrusted bytes apart, uses nothing of the host; the rest uses files, input, output and arguments. Anything more is E410 at compile time. |
| `host.files` | No path leads out of the working directory. |

`tests/test_kv.py` checks this, with a cut at every byte of the last record.

```sh
python3 -m unittest tests.test_kv
./crank test --backend all applications/kv/checks.crk
```
