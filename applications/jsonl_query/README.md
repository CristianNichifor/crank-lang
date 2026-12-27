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

Every physical line counts, including blank lines, so a blank line is a
record error. CRLF and a final line without LF are accepted. Each line can
contain up to 65,535 bytes before its LF, counting any CR. The program
reports malformed JSON, non-object records and overlong lines on stderr with
one-based line numbers. It resumes at the following line. The line reader
and string decoding each use a reusable 64 KiB buffer. JSON validation
applies the nesting limit of `core:json`. The output value and its newline
reuse the decoding buffer and are passed to the stream together. A slow
consumer can delay the next read.

Exit status is 0 for a clean stream, 1 if any records were invalid, or 2 for
a usage or I/O error. Results already written to stdout can be used after a
record error. The summary is printed after normal EOF. A failed result or
diagnostic write stops the scan immediately. A failure writing the summary
also gives status 2. Earlier output may already have reached the consumer.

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

The query holds views into the argument buffer and travels by value. For
the projection, binding `value.raw` to a local `[]u8` before constructing
the result lets the compiler track its source. Write the result before
asking the reader to refill the buffer.
