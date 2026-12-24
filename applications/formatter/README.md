# Formatter

Formats Crank source as [`./crank fmt`](../../docs/guides/formatter.md) does, written in
Crank: the same bytes for every file, and a refusal of the same files. It is an ordinary
program and replaces nothing in the compiler.

```sh
./crank build applications/formatter/main.crk --release --target native -o outputs/formatter
outputs/formatter/program --check --skip-invalid tests/pass
outputs/formatter/program my-program/main.crk my-program/library
```

## Usage

```text
formatter [--check] [--skip-invalid] FILE or FOLDER ...
```

| Argument | Meaning |
| --- | --- |
| `FILE` | a file, whatever its name |
| `FOLDER` | all `.crk` files beneath it; hidden names and symbolic links are passed over |
| `--check` | write nothing, and name each file that is not formatted |
| `--skip-invalid` | pass over files that are refused, such as tests of the compiler's refusals |
| `--` | what follows is a file or a folder, also when it starts with `-` |

The status is 0 when all files are formatted, 1 when one is refused or `--check` finds one
that is not formatted, and 2 when the program stopped or could not read or write a file.
What it says goes to standard error:

```text
main.crk: needs formatting
library/list.crk:14:9: E002: unexpected text
```

A file is written only when its text changes. The new text is written beside it and then
takes its place, so a file that is read-only in a writable folder is replaced too.

## How it works

The formatter changes the blanks between tokens and nothing else. To tell `a - b` from `-b`
it needs the whole syntax tree, and `crank fmt` also refuses a file for reasons that are
found before types are checked, so those checks are here as well.

| Module of `syntax/` | What it does |
| --- | --- |
| `lexer`, `words` | bytes to tokens and comments |
| `tree`, `parser`, `declarations`, `catches` | tokens to a syntax tree |
| `strings`, `numbers`, `linear`, `types` | literals, array lengths and types |
| `constants`, `traits` | what the compiler refuses in constants, aliases, traits and impls |
| `roles`, `layout` | the tree to a role for each operator, and tokens to text |
| `source` | one text through all of them |

A refusal has the code, the line and the column of the compiler, and a shorter message: an
error value has no room for the name of what was found.

The output matches `crank fmt` exactly, and `tests/test_formatter_application.py` compares
the two over every `.crk` file of the repository. That includes two places where `crank fmt`
leaves something out, which are copied on purpose:

- operators in the value of a constant that is a plain number keep the blanks of the source:
  `const A: u32 = 1+2`;
- so do operators in the length of an array type: `[N+1]u8`.

A change of `crank fmt`, or new syntax in a file of the repository, needs the same change
here, or that test fails.

## What it may do

`crank.toml` gives `syntax/`, which reads the untrusted text, nothing of the host. The
rest uses files, what the user names (`anywhere`), output and arguments.

```sh
python3 -m unittest tests.test_formatter_application
./crank test --backend all applications/formatter/checks.crk
```
