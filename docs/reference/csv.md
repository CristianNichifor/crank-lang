# Streaming CSV

Import `"core:csv"` to decode or write comma-separated records. Fields are
bytes. The codec preserves spaces, NULs, non-UTF-8 data and line endings
inside quotes. It does no header processing or conversion.
A caller can enforce a schema as each field arrives.

## Read and write a record

Start with `csv.new()`. Feed each byte exactly once, retaining the reader and
the contents of the scratch buffer across input chunks. A completed field
occupies `scratch[0..event.size]` when `event.ready` is true. Read or copy it
before feeding the next byte. If `event.last` is also true, this field ends
the record. A pause needs no special handling. Resume at the next byte.

Call `csv.finish(mut reader)` once at end of input. Process its event in
the same way to capture the last field when the final newline is absent.

```crk test
import "core:csv"

test "rewrite an unterminated record with canonical CRLF" {
    mut reader = csv.new()
    mut scratch = [8]u8 { repeat 0 }
    mut out = [32]u8 { repeat 0 }
    mut used: usize = 0
    let input = "name,\"a,b\""
    for byte in view(input) {
        let event = try csv.feed(mut reader, byte, mut scratch)
        if event.ready {
            used += try csv.write_field(mut out[used..], scratch[0..event.size], event.last)
        }
    }
    let final = try csv.finish(mut reader)
    if final.ready {
        used += try csv.write_field(mut out[used..], scratch[0..final.size], final.last)
    }
    assert(out[0..used] == "name,\"a,b\"\r\n")
}
```

Outside quotes, LF and CRLF end records. A blank line contains one empty
field. A trailing delimiter starts an empty final field. Empty input and a
newline at EOF produce no extra record. A quoted field starts with a
double quote as its first byte. Inside it, two double quotes decode to one.
Only a delimiter, record ending or EOF can follow a closing quote.

## Read other delimiters

Use `try csv.delimited(';')` to read semicolon-separated fields, or
`try csv.select_delimited_column(2, ';')` to keep only the second field.
Any single byte except a double quote, CR or LF can separate fields.
The reader compares this byte only outside quotes. A comma in the input
is ordinary data when the delimiter is different. The writer always
uses commas, including when rewriting input read with another delimiter.

## Read one column per record

Use `csv.select_column(n)` to retain one field by its one-based `u32`
position. Keep the same scratch buffer for the **whole record**. The
decoder checks every field for CSV syntax and stores only the selected
field. Even a very long quoted field in another column needs no space in
that buffer.

```crk test
import "core:csv"

test "select the second field" {
    mut reader = try csv.select_column(2)
    mut scratch = [2]u8 { repeat 0 }
    for byte in view("long,ok,trailing") {
        let row = try csv.feed_column(mut reader, byte, mut scratch)
        assert(!row.ready)
    }
    let final = try csv.finish_column(mut reader)
    assert(final.ready and final.fields == 3 and final.found)
    assert(scratch[0..final.size] == "ok")
}
```

Both `feed_column` and `finish_column` return a `ColumnEvent`.
When `ready` is true, `fields` gives the complete record width as a `u64`.
A short record has `found == false`. An empty selected field has
`found == true` and `size == 0`. Consume `scratch[0..size]` before the
next feed. An error in a later field prevents that record from being
delivered. Call `finish_column` once at EOF and discard the reader after
finish or failure. See [CSV counts](../../applications/csv_counts/README.md)
for grouping by a selected field.

## Space and failures

The ordinary reader needs space for the largest **decoded** field. Its state holds
no reference to either input or output. Keep using the same scratch buffer
until the field is ready. A failure can leave a partial field there, and
earlier fields remain delivered. Discard the reader after failure or finish.

`csv.write_field(mut output, field, last)` returns the number of bytes
written, including the comma when more fields follow or CRLF when `last`
is true. Fields containing comma, CR, LF or double quote get outer quotes
and one extra byte per double quote. Other fields are copied verbatim.
The writer checks space before changing any byte. Retry a short write with
a larger buffer.

| `csv.Error` | Cause |
| --- | --- |
| `UnexpectedQuote` | Quote in an unquoted field |
| `AfterQuote` | Unexpected byte after a closing quote |
| `MissingQuote` | EOF inside a quoted field |
| `MissingLF` | Bare CR outside quotes |
| `FieldTooLong` | Insufficient decode space |
| `CsvReaderFinished` | Feed or finish after failure or finish |
| `NoRoomForField` | Encoded field and delimiter do not fit |
| `InvalidCsvColumn` | Column zero requested |
| `InvalidCsvDelimiter` | Double quote, CR or LF requested as a delimiter |
| `TooManyFields` | Record width exceeds `u64` during column selection |
