# Config check

```sh
./crank build applications/config_check/main.crk --target native --release -o outputs/config-check
outputs/config-check/program config.json
./crank run applications/config_check/main.crk < config.json
```

The program reads a JSON document from the file it is given, or from standard
input without one, checks its syntax and a small schema, and prints every
problem as `line:column: message`, in source order. The status is 0 when there
is nothing to report, 1 when there are problems, and 2 when the input cannot be
read (no such file, a directory, more than one argument, more than 4 MiB).

```text
3:11: port must be between 1 and 65535
4:14: workers must be an integer
5:15: unexpected character
```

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

The whole input is held in memory (at most 4 MiB), so diagnostics can quote
the source; the cost is the input, the 16 levels of recursion, and a set of keys
per object.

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
