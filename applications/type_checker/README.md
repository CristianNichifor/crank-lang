# Type checker

Checks the types of programs in a small language of its own, and names every mistake of a
program in one run. It is a test of Crank on a program that is built like a compiler: names,
a syntax tree, modules, inferred types and exhaustive matches. It does not check Crank, and
it is no part of the compiler.

```sh
./crank build applications/type_checker/main.crk --release --target native -o outputs/type_checker
outputs/type_checker/program my-program/main.tiny
```

```text
my-program/main.tiny:4:22: error[E001]: expected Int, found Str
        let total = area("wide", 3);
                         ^^^^^^
my-program/main.tiny:1:9: note: the parameter is declared here
    fn area(width: Int, height: Int) -> Int { return width * height; }
            ^^^^^
```

## Usage

```text
type_checker [--brief] [--bundle] FILE.tiny
```

| Argument | Meaning |
| --- | --- |
| `FILE.tiny` | the first module; `import other` reads `other.tiny` in the same folder |
| `--brief` | one line for each problem: its place, its code and the place of its note |
| `--bundle` | the file holds all modules, each behind a line `--- name`; the first one is where the check starts, and text before it is ignored |

The status is 0 for a program without a problem, 1 when there is one, and 2 when the checker
stopped or could not read the first file. Problems go to standard output, sorted by the name
of the file and the place. Columns count bytes.

## The language

A program is a set of modules. There is no module system beyond `import`: `other.name` is an
item of the module `other`. The checker does not run programs.

```text
file      = { "import" name | function | record | enum }
function  = "fn" name [ params ] "(" [ name ":" type { "," name ":" type } ] ")" [ "->" type ] block
record    = "type" Name [ params ] "{" [ name ":" type { "," name ":" type } ] "}"
enum      = "enum" Name [ params ] "{" [ variant { "," variant } ] "}"
variant   = Name [ "(" type { "," type } ")" ]
params    = "[" Name { "," Name } "]"
type      = path [ "[" type { "," type } "]" ]
path      = [ name "." ] Name

block     = "{" { statement } "}"
statement = "let" name [ ":" type ] "=" expr ";" | name "=" expr ";" | "return" [ expr ] ";" | expr ";"
          | "if" expr block [ "else" ( block | if-statement ) ] | "while" expr block
          | "match" expr "{" { pattern "=>" block } "}"
pattern   = "_" | name | number | text | "true" | "false" | path "." Name [ "(" pattern { "," pattern } ")" ]

expr      = unary { operator unary }          (|| && == != < <= > >= + - * / %, loosest first)
unary     = ( "-" | "!" ) unary | primary { "." name | "(" [ expr { "," expr } ] ")" }
primary   = number | text | "true" | "false" | name | "(" expr ")"
          | path "." Name [ "(" expr { "," expr } ")" ] | path "{" [ name ":" expr { "," name ":" expr } ] "}"
```

A `name` starts with a small letter or `_`, a `Name` with a capital. Each list may end in a
comma. `//` starts a comment. `==` and `!=` bind less tightly than `<`, and all operators
group to the left.

- The types are `Int`, `Bool`, `Str`, `Unit`, records and enums. A function without `->` gives `Unit`.
- A function, record or enum may have type parameters. They are never written at a use:
  they follow from the arguments. A type that stays open at the end of a function is a
  problem, but a later statement may give it: `let a = Option.None; a = Option.Some(1);`.
- `==` compares two values of one type, whatever the type is.
- A `match` must cover every value, and each arm must be reachable.
- A function with a result needs a `return` on every way through it. A loop does not count.
- A local may be assigned to and may hide an earlier one. Functions are no values.

## What it says

| Codes | About |
| --- | --- |
| T001 to T004 | text that is no token, an open text, an unknown escape, a number above 2^63 - 1 |
| P001, P002 | something else was expected; nesting deeper than 20 levels |
| M001, M002 | a module without a file; an import that closes a circle |
| N001 to N008 | a name that stands twice or is reserved; an unknown name, type, variant, field or member; no record |
| E001 to E012 | a wrong type; a wrong number of arguments or type arguments; an open type; a missing field or return; no function, no value; a type that holds itself or is too large |
| X001 to X003 | a match with a gap, and a value in it; an arm that is never reached; a match too large to check |

A mistake is said once. A wrong name, type or item stands for anything after it, and what
follows from it is silent. A syntax error ends its item only, so the rest of the file is still
checked, and uses of the broken item are not blamed.

## Limits

The text is not trusted, so each input ends in a report or in one of these problems:

- 20 levels of nesting. Each operator, field or call in a chain is one level, so a sum has at most
  19 terms. Each block is one, too. The 64 KiB stack of the Wasm backends sets this number:
  they reach about 40, and the frames of one Clang are larger than those of another.
- types of 40 levels, and 10,000 steps for one comparison of two types
- 2,000,000 rows and 250 columns for one match
- names, types and lines are cut in messages; the text of all files is at most 2 GiB

Many locals in one function, many fields in one record or many variants in one enum take time
that grows with the square of their number: 20,000 parameters take about 0.4 seconds.

## How it works

| Module of `checker/` | What it does |
| --- | --- |
| `source`, `tokens`, `lexer` | the text of all files as one, and its tokens |
| `tree`, `parser` | tokens to a tree in tables; `ids` has a type for each table's places |
| `modules`, `declare`, `lookup`, `scopes`, `resolve` | imports, items, and what each name stands for |
| `types`, `infer` | types that exist once each, and inference by unification |
| `exhaust` | matches, by the matrix method of Maranget (Journal of Functional Programming 17, 2007) |
| `problems`, `report` | problems as numbers, and the text for them |
| `context`, `check`, `bundle` | what the passes share, their order, and many modules in one text |

`crank.toml` gives `checker/`, which reads the untrusted text, nothing of the host. Only
`main.crk` opens files.

## Tests

`model.py` is a second checker, in Python: objects and recursion in place of tables.
`programs.py` writes random programs, without a mistake or with one planted at a known
place, and damages them. The tests compare the two checkers and the planted places, and
compare whole reports with `tests/fixtures/type-checker-cases.txt`.

```sh
python3 -m unittest tests.test_type_checker_application
./crank test --backend all --steps 5000000 applications/type_checker/checks.crk
```
