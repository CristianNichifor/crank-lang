# Query JSON Lines

`jsonl_query FILTER_FIELD STRING_VALUE OUTPUT_FIELD [FILE|-]` reads one JSON
object per line. It selects objects whose top-level filter field is a JSON
string equal to the supplied UTF-8 argument, then emits the top-level output
field as one JSON value per line. String comparison is case-sensitive and
decodes JSON escapes without normalizing Unicode. If a key appears twice, its
first occurrence wins.

Build the CLI from the repository root and pipe records into it.

```sh
./crank build applications/jsonl_query/main.crk --target native -o outputs/jsonl_query
printf '%s\n' '{"kind":"ok","id":7}' '{"kind":"skip","id":8}' '{"kind":"ok","id":null}' |
    outputs/jsonl_query/program kind ok id
```

The selected IDs appear on stdout, one per line.

```text
7
null
```

Stderr reports `lines=3 matched=2 emitted=2 errors=0`. Use a filename as the
last argument to read a file.

```sh
printf '%s\n' '{"kind":"ok","data":{"x":1}}' > records.jsonl
outputs/jsonl_query/program kind ok data records.jsonl
```

This emits `{"x":1}`. An absent output field increments `matched` but
emits nothing. The projected value keeps its original spelling, including
quotes around strings. An absent filter field or a filter field of any other
JSON type never matches. Use `--help` for the command syntax.

## Count matching rows without a projection

The separate [count command](count.crk) reads standard input until EOF.
Pass a top-level field and a UTF-8 string. A matching record needs no
output field. The command compares decoded strings and uses the first
occurrence of a duplicate key, like the basic query above.

```sh
./crank build applications/jsonl_query/count.crk --target native --release --threads 4 -o outputs/jsonl_count
printf '%s\n' '{"kind":"ok"}' '{"kind":"skip"}' | outputs/jsonl_count/program kind ok
outputs/jsonl_count/program --adaptive kind ok < records.jsonl
outputs/jsonl_count/program --bounded kind ok < records.jsonl
```

The first query prints `lines=2 matched=1 errors=0`. Malformed,
non-object, blank and overlong records each add one error. The command
continues, writes one summary to stdout and returns 1 for any record
errors, 0 otherwise. Usage, allocation and stream failures return 2.
The 65,535-byte line limit, CRLF and final unterminated line rules
match the projection command.

The default streams serially with one line reader and one decode buffer.
Both optional policies group up to 16,384 records in at most 2 MiB of
line data per window, with a separate offset index and four 64 KiB decode
buffers. They reserve space for one maximum-length line before reading
another. Each worker returns counts for its claimed rows. The caller
joins the four workers before reusing the window.

- `--adaptive` targets 16 claims per full window.
- `--bounded` caps that grain at 128 records. Try this when long messages
  arrive together and one adaptive claim would hold most of the work.

In the [fixed-budget scheduling trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53313532034)
the cap won all 144 warm comparisons for midpoint clusters of 256 to
1,024 long records. On x64, serial won all 12 single-process wall-time
comparisons against the cap. The [trial](../../benchmarks/task-jsonl/README.md#varying-cluster-width-at-a-fixed-byte-budget)
used resident input and a scoring kernel. Measure the complete command
on your own stream, including input and copying costs.

## Page through results

Prefix any query with `--skip N` to discard the first N complete rows
or `--limit N` to stop after writing N rows. These options and
`--max-errors N` can appear in any order, each at most once. They take
unsigned decimal integers up to
18446744073709551615. Only `--skip` accepts zero. With three or four
arguments left, each flag stays a literal filter field.

```sh
printf '%s\n' '{"kind":"ok"}' '{"kind":"ok","id":7}' '{"kind":"ok","id":9}' |
    outputs/jsonl_query/program --limit 1 kind ok id
```

This prints `7` and reports `lines=2 matched=2 emitted=1 errors=0`.
A missing projection consumes no output slot. In `--project` mode one
array counts as one row. The reader can buffer bytes from later records,
but the query stops parsing and requesting input as soon as the last row
is written. Errors before that point still affect the exit status.

To get the next page, run the same input again with `--skip 1 --limit 1`.
This prints `9` and reports `lines=3 matched=3 emitted=1 errors=0`.
Skipped rows count as matches. Only written rows count toward `emitted`.
The command scans from the beginning and reports malformed records even
while skipping. It keeps no list of skipped rows.

## Select nested values

Use `jsonl_query --pointer FILTER_POINTER STRING_VALUE OUTPUT_POINTER FILE|-`
to select a string and project a value inside nested objects or arrays.
Supply a filename or `-` for standard input. With three or four arguments,
the command treats `--pointer` as a literal field name.

```sh
printf '%s\n' '{"meta":{"kind":"ok"},"rows":[{"a/b":1.00e2}]}' |
    outputs/jsonl_query/program --pointer /meta/kind ok /rows/0/a~1b -
```

This prints `1.00e2`. A slash starts each path component. Write `~1` for
a slash in a key and `~0` for a tilde. An empty pointer identifies the
whole object, so passing `''` as the output pointer emits each matching
record without surrounding whitespace. Array indices start at zero and
take decimal digits without leading zeros. On an object, `01` is a
literal key. On an array, it yields a missing value.

Both pointers are checked before opening the input. An invalid escape
or missing initial slash in a nonempty pointer is a usage error. The
first matching key at each level wins. A missing filter skips the
record and a missing projection leaves it matched without output.

## Filter by JSON type and value

Use `jsonl_query --scalar FILTER_POINTER JSON_SCALAR OUTPUT_POINTER FILE|-`
to match a number, boolean, null or string. Both pointers use the same
rules as `--pointer`. With three or four arguments, `--scalar` remains
a literal field name.

```sh
printf '%s\n' '{"ok":true,"id":7}' '{"ok":"true","id":8}' |
    outputs/jsonl_query/program --scalar /ok true /id -
```

This prints `7`. Pass `'"true"'` instead to match the string and print
`8`. A filter of `null` selects an explicit JSON null. Missing fields never
match. Numbers compare by exact spelling without numeric conversion, so
`1`, `1.0` and `1e0` are distinct, as are `-0` and `0`. Strings compare
by decoded UTF-8 bytes, including escaped characters.

The command checks the filter before opening the input. Supply a single
JSON scalar of up to 65,535 bytes, including surrounding JSON whitespace.
Invalid JSON, arrays, objects and unpaired surrogate escapes are usage
errors. A quoted string filter is decoded once into a buffer no larger than
its original spelling. Numeric and literal filters borrow their argument
bytes directly.

## Project several values into one array

Use `jsonl_query --project FILTER_POINTER STRING_VALUE FILE|- OUTPUT_POINTER...`
with one to sixteen output pointers. Place the input filename or `-` before
the output pointers. With three or four arguments, `--project` remains a
literal field name.

```sh
printf '%s\n' '{"kind":"ok","id":7,"data":[1.00e2]}' '{"kind":"ok","id":9}' |
    outputs/jsonl_query/program --project /kind ok - /data/0 /id /id
```

The first record prints `[1.00e2,7,7]`. The second matches but lacks
`/data/0`, so it emits nothing. Stderr reports
`lines=2 matched=2 emitted=1 errors=0`.

Each emitted array follows the requested order and retains duplicate
selections and original value spellings. One pointer still produces an
array. Every pointer is checked before the input opens. All selected
values must be present before any part of the row is written. JSON null
counts as present. Passing `''` projects the whole record. Wrapping a
64-level record this way exceeds the JSON nesting limit and counts as
a record error. In this case the diagnostic names the projected array.
An input that already exceeds the limit gets the ordinary JSON nesting error.

## Record handling

Every physical line counts, including blank lines, so a blank line is a
record error. CRLF and a final line without LF are accepted. Each line can
contain up to 65,535 bytes before its LF, counting any CR. The program
reports malformed JSON, non-object records and overlong lines on stderr with
one-based line numbers. A line containing only spaces, tabs or CR counts as
blank. A valid array or scalar reports `expected a JSON object`, while
a malformed array such as `[1,]` reports `invalid JSON syntax`. The query
resumes at the following line. The line reader
uses a reusable 64 KiB buffer. JSON validation applies the nesting limit of
`core:json`. A second reusable buffer holds the decoded filter string, then
the complete output row including LF. It uses 64 KiB for a single value.
For `--project` with one column it adds two bytes. With multiple columns
it starts at 64 KiB. When the buffer fills, the query checks the remaining
pointers before allocating. A missing path discards the row even if its
earlier columns already exceeded the buffer. For a complete projection
that needs more space, the buffer grows once to 64 KiB per column plus
two bytes, enough for every pointer to
select the whole input object. The command retries that line before
counting or writing it. A failed allocation stops the scan with status 2
and no partial row. A slow consumer can delay the next read.

By default, the query continues after every bad record. Use `--max-errors N`
to stop after reporting N bad records, even while skipping output rows.
Each overlong record counts once, after its LF or EOF. The first limit
reached ends the scan. For example, this command prints `7`, reports line
2, and exits with status 1 and `lines=2 matched=1 emitted=1 errors=1`.

```sh
printf '%s\n' '{"kind":"ok","id":7}' 'bad' '{"kind":"ok","id":9}' |
    outputs/jsonl_query/program --max-errors 1 kind ok id
```

Exit status is 0 for a clean stream, 1 if any records were invalid, or 2 for
a usage or I/O error. Results already written to stdout can be used after a
record error. If a read fails, the diagnostic names the next physical line
being read, even while skipping rows or draining an overlong line. The
incomplete record produces no output and the command exits with status 2
without a summary. The summary appears at EOF or when either limit is reached.
A failed result write identifies the physical input line that produced the
row, even after skipped or malformed records. The scan stops immediately
with status 2 and no summary. Earlier rows and part of the failed row may
already have reached the consumer. A failed diagnostic or summary write
also stops the command with status 2. The command makes no further writes
to stderr after a failed diagnostic or summary, even if a prefix got through.

```sh
./crank fmt --check applications/jsonl_query/main.crk
./crank test applications/jsonl_query/main.crk --backend all
python3 -m unittest discover -s tests -p test_jsonl_query.py
```

## Library and language notes

The [line reader](../../docs/reference/lines.md) lets this CLI report the
physical line number and continue after invalid input. The simpler
`core:json_lines` visitor stops at the first parsing error. `core:json`
handles escaped field names and values, so the query needs no JSON tokenizer.

The scan takes separate [output sinks](../../core/io_sink.crk) for projected
values and diagnostics. The CLI lends stdout and stderr. A test lends two
fixed-size memory buffers instead and checks both byte sequences across an
input refill. The caller retains the streams or storage throughout.

The query borrows the argument buffer and any decoded string filter.
The scan copies each selected value from the current input line into the
output buffer and writes the staged row before asking the reader to refill.

If a custom sink confirms a prefix of a projected row before failing,
the error includes the number of confirmed bytes in that row. The scan
stops immediately. Standard output can fail without reporting partial
progress, so its diagnostic gives only the physical input line.
