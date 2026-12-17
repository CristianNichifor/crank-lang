# Link check

Checks the links between the Markdown pages of one folder. The same program runs
native and as a WebAssembly module whose host gives it that folder and nothing else.

```sh
./crank build applications/link_check/main.crk --release --target native -o outputs/link-check
(cd applications/link_check/sample && ../../../outputs/link-check/program)

./crank build applications/link_check/main.crk --target wasm --wasi --wasm-backend direct -o outputs/link-check-wasi
wasmtime run --dir=applications/link_check/sample::. outputs/link-check-wasi/module.wasm
```

Both print `sample.txt`:

```text
README.md:6: LICENSE: no such file or directory
changes.md:4: guide/old.md: no such file or directory
changes.md:5: ../teapot/README.md: leaves the folder
guide/install.md:11: img/flow.png: no such file or directory
guide/pump settings.md:3: table%2.md: a % needs two hexadecimal digits
4 pages, 12 local links, 5 problems
```

The status is 0 when every link leads somewhere, 1 when there are problems, and 2
when the folder cannot be read. Without `--dir` the module ends with status 2 and
`link_check: the host gives the program no file access`.

## What is checked

Every `*.md` file beneath the working directory, in the order of the names, the files
of a folder before the folders in it. Hidden names and symbolic links are passed
over, and a link that crosses a symbolic link is a problem. A link is the target of
`[text](target)`, `![image](target)` or `[name]: target` outside code. What
follows `#` or `?` is not checked, and neither are URLs. A target that starts with
`/` starts at the folder, and `%20` stands for a space. The text of a link and a
code span may go over several lines.

## What it may do

| Guard | What it stops |
| --- | --- |
| `[permissions]` in `crank.toml` | `markdown/`, which reads the untrusted text, uses nothing of the host; `main.crk` uses files and output. Anything more is E410 at compile time, `anywhere`, the right to open other folders, included. |
| `host.files`, a `DirectoryAccess`, and `Path` | No page can make the program open a name outside the folder, with `..`, an absolute path or a link. |
| The imports of the module | Ten WASI calls: write output, read, list, open, look, close and end. None makes, renames or removes a file, and none asks for arguments, environment or time. |
| The host | The module reaches only the folder after `--dir`. |

`tests/test_link_check.py` checks each of them.

```sh
python3 -m unittest tests.test_link_check
./crank test --backend all applications/link_check/checks.crk
```
