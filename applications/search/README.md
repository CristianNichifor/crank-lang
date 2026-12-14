# File search

Searches a text in all files beneath one folder. The same program runs native and as
a WebAssembly module whose host gives it that folder and nothing else.

```sh
./crank build applications/search/main.crk --release --target native -o outputs/search
(cd applications/search/sample && ../../../outputs/search/program pump)

./crank build applications/search/main.crk --target wasm --wasi --wasm-backend direct -o outputs/search-wasi
wasmtime run --dir=applications/search/sample::. outputs/search-wasi/module.wasm pump
```

Both print `sample.txt`:

```text
README.md:3:5: The pump stands in hall 2. Read the manual before you open the pump.
log/monday.txt:1:7: 08:10 pump started
log/monday.txt:2:12: 09:45 über pump: valve stuck
log/tuesday.csv:1:6: time,pump,bar
```

## Usage

```text
search [--count] [--name PATTERN] TEXT
```

| Argument | Meaning |
| --- | --- |
| `TEXT` | bytes to look for in one line, upper and lower case apart; no pattern |
| `--count`, `-c` | print `file:lines` for each file with the text, not the lines |
| `--name PATTERN`, `-n PATTERN` | only files whose name fits: `*` is any characters, `?` one |
| `--` | what follows is the text, also when it starts with `-` |

Each line with the text is printed once, as `file:line:column: line`, where the column
is the character at which the first place starts. The order is fixed: names by their
bytes, the files of a folder before the folders in it. Hidden names, symbolic links
and files with a NUL byte are passed over.

The status is 0 when the text was found, 1 when it was not, and 2 when the program
stopped or a file or folder could not be read. That is named on standard error, as
`search: log/closed.txt: permission denied`, and the search goes on.

## What it may do

| Guard | What it stops |
| --- | --- |
| `[permissions]` in `crank.toml` | `matching/`, which goes through the untrusted files, uses nothing of the host; the rest uses files, output and arguments. Anything more is E410 at compile time. |
| `DirCap` and `Path` | The program cannot open a name outside the folder, with `..`, an absolute path or a link. |
| The imports of the module | Twelve WASI calls: write output, read, list, open, look, close, arguments and end. None makes, renames or removes a file, and none asks for environment or time. |
| The host | The module reaches only the folder after `--dir`. |

`tests/test_search.py` checks each of them.

```sh
python3 -m unittest tests.test_search
./crank test --backend all applications/search/checks.crk
```
