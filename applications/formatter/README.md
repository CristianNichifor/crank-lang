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
library/list.crk:14:9: E002: Expected ')', found '{'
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
| `refusal`, `messages` | why a text is refused, and the text for it |
| `source` | one text through all of them |

A refusal has the code, the line, the column and the message of the compiler. It leaves the
parser as an [error with data](../../docs/design/error-data-design.md): the token to blame,
and one more number where the message needs it, such as the token that was expected or the
place of a type in the tree. `messages` reads the names and values from the tree, so a file
that is accepted pays for none of it.

The output matches `crank fmt` exactly, and `tests/test_formatter_application.py` compares
the two, messages included, over every `.crk` file of the repository and over
`tests/fixtures/formatter-refusals.txt`, which has a line for nearly every message. A change of `crank fmt`, or new syntax in
a file of the repository, needs the same change here, or that test fails.

Known differences, all in files that are refused by the compiler: nesting beyond 180 levels
and a file that is not UTF-8 have messages of their own; the signature of a trait is not
compared with an impl `from fields`; two impls that name one type by an alias and by its own
name are not found to conflict; `([]T)` as an operand is refused one token early; and an
alignment of 2^64 or more is always called no power of two.

## What it may do

`crank.toml` gives `syntax/`, which reads the untrusted text, nothing of the host. The
rest uses files, what the user names (`anywhere`), output and arguments.

```sh
python3 -m unittest tests.test_formatter_application
./crank test --backend all applications/formatter/checks.crk
```
