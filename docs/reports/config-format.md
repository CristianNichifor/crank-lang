# Configuration format

[The report example](../../examples/config-arena-report.crk) reads a configuration from
stdin. The parser validates UTF-8 before parsing any lines. A leading BOM is a
syntax error. Lines end in LF or CRLF, and the final terminator is optional.
Any CR outside CRLF is a syntax error, including in comments.

- Use space and tab around tokens. Blank lines and lines whose first
  non-space, non-tab byte is `#` are ignored. Comment content after `#` is
  subject only to the UTF-8 and bare-CR checks. Inline comments are unsupported.
- A section header is `[name]`. Entries before the first header use the empty
  section name. Later headers may reopen a section.
- Section and key names match `[A-Za-z_][A-Za-z0-9_-]*` and are case-sensitive.
- An entry is `key = "value"`. A value can be empty. It can contain raw UTF-8
  except for unescaped quotes, backslashes, ASCII control bytes and DEL.
  The only escapes are `\\`, `\"`, `\n`, `\r` and `\t`.
- Each section and key pair may appear once. The parser validates the complete
  line before checking for duplicates.

The parser returns entries in source order. Each entry owns its section, key,
and decoded value bytes. Report generation reads those entries before releasing
all parse storage and writing the result.

## Output

A successful run exits 0 and prints one line, ending in LF:

```text
entries N section-bytes S key-bytes K value-bytes V digest D
```

The byte counts sum the decoded field lengths for every entry. The digest
starts at 1. For each entry in source order, fold its section, key and decoded
value in that order. Append one zero byte after each field, including empty
fields. For each byte, update `digest = (257 * digest + byte) % 65521`. Empty
input gives zero counts and digest 1.

A configuration error exits 1 and prints one line:

```text
error KIND bytes START END
```

`START` and `END` are zero-based, half-open offsets into the original input.
A line's first bare CR takes precedence over that line's token errors. Errors
on earlier lines still come first; whole-input UTF-8 validation comes first
overall.

| Kind | Span |
| --- | --- |
| `invalid-utf8` | The entire input |
| `syntax` | The offending byte, or a zero-width span at the first CR/LF terminator byte or at EOF if a required token is missing |
| `invalid-escape` | The backslash and the following byte, or just the backslash if the line ends there |
| `duplicate-key` | The second occurrence's key |

Allocation and I/O failures use the existing error message plus LF and exit 1.
Malformed or incomplete input produces no partial summary.

## Run

From the repository root:

```sh
./crank run examples/config-arena-report.crk < examples/config/sample.cfg
./crank run examples/config-arena-report.crk < examples/config/malformed.cfg
```

The [valid sample](../../examples/config/sample.cfg) produces:

```text
entries 5 section-bytes 20 key-bytes 27 value-bytes 34 digest 59794
```

The [duplicate-key sample](../../examples/config/malformed.cfg) exits 1 with:

```text
error duplicate-key bytes 41 45
```

To run the same input on direct Wasm:

```sh
./crank build examples/config-arena-report.crk --target wasm --wasm-backend direct -o outputs/config-arena-report
node runtime/js/wasm-call.mjs outputs/config-arena-report < examples/config/sample.cfg
```

The full-input report and digest provide a reproducible check for larger
workloads. `core:config` finds duplicate keys with an index. The linear and the
hashed reference parsers of the [benchmarks](../../benchmarks/config/README.md)
accept the same format.
