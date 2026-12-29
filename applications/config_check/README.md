# Config check

```sh
./crank build applications/config_check/main.crk --target native --release -o outputs/config-check
outputs/config-check/program config.json
./crank run applications/config_check/main.crk < config.json
```

Pass a filename to check one JSON document. With no arguments or a lone
`-`, the checker reads standard input. Pass `-- FILE` to treat a name
like `--help` or `-` literally. Empty paths, unknown options and extra
arguments are rejected before input is read.

```sh
./crank run applications/config_check/main.crk -- --help
printf '%s' '{"name":"api","port":8080,"limits":{"memory":64}}' | outputs/config-check/program -
outputs/config-check/program -- --help
```

The last command checks a file named `--help`. Both `-h` and `--help`
alone print usage without opening a file or reading stdin.

| Status | Meaning | Output |
| --- | --- | --- |
| 0 | Valid document or help requested | Silent on success, help to stdout |
| 1 | JSON syntax or schema problems | One `line:column: message` or JSON record per problem on stdout, in source order |
| 2 | Usage, read, resource or write failure | Diagnostic on stderr when available |

The [project manifest](crank.toml) allows arguments, input, output and file
reads with named paths. File input uses `fs.open_path`, which requires
`anywhere` even when the program is invoked with stdin. The manifest is
checked for the whole application. Removing that permission produces E410
before the program runs. Network, child process and environment access are
outside the permission set.

Example diagnostics follow.

```text
3:11: port must be between 1 and 65535
4:14: workers must be an integer
5:15: unexpected character
```

## Structured diagnostics

Pass `--json` first to emit [JSON Lines](../../docs/reference/log.md) on
stdout. It accepts the same input forms, including `--json -- --json` for
a file named `--json`. Help must stand alone. Usage and I/O errors still
go to stderr as text. A valid document produces no records.

```sh
printf '\n  ?' | outputs/config-check/program --json -
```

This command exits with status 1 and prints one line.

```json
{"level":"error","message":"unexpected character","fields":{"line":"2","column":"3"}}
```

The two locations are one-based decimal strings. The checker reuses
a 2048-byte output buffer, enough for a 320-byte message even if each
byte needs a six-byte escape, plus both coordinates and framing. It emits
at most 101 records, including the final limit diagnostic. Encoding
finishes before each write. If a write fails, a consumer may have a
partial record and should check for status 2.

This mode needs argument access and the same permissions as text mode.
The native executable and interpreter accept the flag. The benchmark
Wasm runner supplies stdin only. The encoder tests run on all four engines.

## Schema

It is written in `main.crk` (`ROOT` and `LIMITS`):

```text
{
  "name":    string of 1 to 64 characters, required
  "port":    integer from 1 to 65535, required
  "workers": integer from 1 to 256
  "debug":   true or false
  "tags":    up to 8 strings of 1 to 32 characters
  "limits":  { "memory": integer from 1 to 1048576, required
               "timeout": integer from 0 to 3600 }, required
}
```

A number with a fraction or an exponent is not an integer, however round. An
integer with more digits than any range is simply out of range. `null` is never
a right value. Lengths count characters (code points; an escaped surrogate pair
is one), columns count characters too, and both start at 1. A line ends at LF;
CR is blank space.

## Problems

A schema problem does not stop the check. In source order they are: a wrong
type or range at the start of the value (a string or number that is itself
malformed has no schema problem), an unknown or duplicate key at the key (the
text of the key follows when it is plain ASCII and at most 40 bytes of source;
keys are compared after escapes are decoded), a key of more than 256 decoded
bytes, more than 8 tags at the ninth, and each missing required field at the
closing brace of its object. A duplicate key's value is checked for syntax only.

A syntax error ends the check, with one more line at the byte where it is
found: unexpected end of input, unexpected character, expected a string key,
expected ':' after the key, expected ',' or '}' (or ']'), invalid escape,
invalid \u escape, unpaired surrogate escape, control character in string,
invalid UTF-8 (inside strings only; elsewhere a non-ASCII byte is an unexpected
character, as a byte order mark is), invalid number, unexpected content after
the document. Nesting deeper than 16 levels is an error at the bracket that
passes it, so a hostile input costs a few frames. After 100 problems the check
stops with "too many problems, giving up" at the 101st.

The checker keeps up to 4 MiB of input in memory so diagnostics can quote
the source. It reads at most one extra byte to detect an oversized document,
even when a short read leaves only a few bytes of space. The other costs are
the 16 levels of recursion and a set of keys per object.

## Files

`syntax.crk` reads tokens (blanks, strings with escapes, numbers, words) and
fails with the position of the error. `main.crk` holds the schema, walks the
document with `match` on `Option`, collects `Problem` values with payloads,
and prints them. `oracle.py` is the Python reference model, written from this
text and not from the Crank source. The cases and a seeded random set are in
`tools/bench/benchmark_programs.py` (`config_check`).

```sh
python3 -m unittest tests.test_config_check
./crank test --backend all applications/config_check/main.crk
```

Repeated indentation and blank lines can contain identical eight-byte
blocks. The scanner validates the first block and counts its line feeds.
It reuses that count only for exact matches, then checks the first changed
block again. Each diagnostic remembers the byte offset and character
column for the next report on the same line. A new line or an earlier
offset starts the count again at the line boundary.

### Comparing whitespace scans

Use the [paired workflow](../../.github/workflows/paired-optimization.yml)
to compare the same revision pair on one host. The `changing-block` input
changes the final byte of alternating eight-byte blocks, forcing the
scanner to classify each block. The `repeat-block` control keeps the same
length and line count with identical blocks. Compare both inputs alongside
the standard small, medium and large cases. Report native process times
separately from Clang and Direct Wasm guest times. Check the paired ratios
and their intervals before attributing a change to the scanner.

## Competitor comparison

The [competitor workflow](../../.github/workflows/benchmark-competitors.yml)
runs the [C, Rust, Go, Zig, Blood and Goose ports](../../benchmarks/programs/config-check)
against the same [Python oracle](oracle.py) as Crank. These ports implement
stdin with ordinary text diagnostics. File arguments, help and JSON Lines
are separate Crank application features.

Validation compares exact stdout, stderr and status for every generated
input. Both Wasm engines must consume every byte, including the first
byte over the 4 MiB limit. The compiled cases cover syntax and schema
errors, Unicode, duplicate keys, depth and diagnostic limits, and 24
seeded documents. A representative subset also runs in the interpreter.

The three timed cases are valid documents with increasing whitespace.
They measure scanning and validation with a small schema. They say
little about writing large diagnostic reports. The separate config arena
workload measures a different parser. See the [CI guide](../../docs/guides/ci.md#competitor-benchmarks)
for timing and sampling details.
