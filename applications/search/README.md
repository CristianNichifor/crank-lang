# File search

Searches a text in all files beneath one folder, or in one file. The same program runs native and as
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
search [--count | --files-with-matches | --quiet] [--max-count N] [--name PATTERN] TEXT [FOLDER or FILE]
```

| Argument | Meaning |
| --- | --- |
| `TEXT` | bytes to look for in one line, upper and lower case apart; no pattern |
| `FOLDER or FILE` | where to look, any path of the system, such as `../other` or `/etc/hosts`; without it the working directory |
| `--count`, `-c` | print `file:lines` for each file with the text, not the lines |
| `--files-with-matches`, `-l` | print each matching path once, one per line |
| `--quiet`, `-q` | suppress standard output and report the result by exit status |
| `--max-count N`, `-m N` | show or count at most the first N matching lines in each file |
| `--name PATTERN`, `-n PATTERN` | only files whose name fits: `*` is any characters, `?` one |
| `--` | what follows is the text, also when it starts with `-` |

Each line with the text is printed once, as `file:line:column: line`, where the column
is the character at which the first place starts. The order is fixed: names by their
bytes, the files of a folder before the folders in it. Hidden names, symbolic links
and files with a NUL byte are passed over. With a file argument,
`--name` matches its last path component just as it does during a
folder walk. A different name gives status 1. An error opening the
explicit path still gives status 2.

By default, line display reads one file at a time into memory. With a
positive `--max-count` below 18446744073709551615, it reads in 64 KiB
blocks and keeps selected lines and one unfinished line. After the last
requested line, it checks the remaining bytes without saving them. A
long line before the limit can still require memory proportional to its
length. Both paths check for NUL bytes and read errors before printing
anything from the file. Lines of at least 64 KiB go directly to stdout
after earlier output is flushed. If the destination blocks, the search
waits before continuing.

From the sample folder, `search -l -n "*.txt" pump` prints
`log/monday.txt` once even though two lines match. This mode reuses
a 64 KiB input buffer, enlarged to twice the search text length for
queries longer than 32 KiB. It keeps enough bytes between reads to
find a match across a chunk boundary. It checks the rest of the file for NUL bytes before
printing the path. A positive `--max-count` still yields one path per
matching file. Choose at most one of `--files-with-matches`,
`--count` and `--quiet`.

For scripts, `search -q -n "*.txt" pump` in the sample folder exits with
status 0 and prints nothing. Quiet mode uses the same bounded buffer as
`-l`. It continues through the remaining files after a match so that read
errors still appear on standard error and give status 2.

For example, `search -c -m 2 pump` prints a count of 1 or 2 for each file
that contains `pump`. The limit resets at each file. A line with several
matches counts once, even when it spans several reads. Count mode reuses
the same bounded input buffer as `-l`, so a long line need not fit in memory.
In every mode a NUL suppresses matches for that file, even after the
last requested match. Search still checks the remaining bytes for read
errors and reports the file with status 2 if a read fails.

Use decimal digits from 0 through 18446744073709551615. The last limit
wins. With `-m 0` the search reports no matches and returns 1 unless
there is an error. It checks files for read errors with a reusable
64 KiB buffer even in line display mode.

The status is 0 when the text was found, 1 when it was not, and 2 when the program
stopped or a file or folder could not be read. That is named on standard error, as
`search: log/closed.txt: permission denied`, and the search goes on.

## What it may do

| Guard | What it stops |
| --- | --- |
| `[permissions]` in `crank.toml` | `matching/`, which goes through the untrusted files, uses nothing of the host; the rest uses files, what the user names (`anywhere`), output and arguments. Anything more is E410 at compile time. |
| `DirectoryAccess` and `Path` | No name found in the folder leads out of it, by `..`, an absolute path or a link. |
| `host.anywhere` | Only `open_place` and `search_file` in `main.crk` use it, for the path that the user gives. |
| The imports of the module | Twelve WASI calls: write output, read, list, open, look, close, arguments and end. None makes, renames or removes a file, and none asks for environment or time. |
| The host | The module reaches only the folders after `--dir`. A path in none of them ends with status 2 and `the host gives the program no access to this path`. |

`tests/test_search.py` checks each of them.

```sh
python3 -m unittest tests.test_search
./crank test --backend all applications/search/checks.crk
```
