# Count CSV records by column

Pipe a headerless CSV stream into `csv_counts`. Each output row gives a key and
its record count. The default order follows the decoded UTF-8 bytes of the key. Keys are
case-sensitive. Empty keys count. Unless you pass `--header`, a header counts as data.

```sh
./crank build applications/csv_counts/main.crk --target native -o outputs/csv_counts
outputs/csv_counts/program < applications/csv_counts/orders.csv
```

The [orders](orders.csv) include a multiline field, a comma and escaped quotes.
The [expected rows](expected.csv) appear with CRLF line endings on stdout.

```text
"east,city",2
north,2
"south ""bay""",1
```

## Read other delimiters

Use `--delimiter CHAR` once to change the input separator from a comma
to a tab or any printable ASCII character except a double quote. Pass
the character itself. CSV quoting and doubled quotes still work.

```sh
printf 'id;city\n1;east,city\n2;"west;bay"\n3;east,city\n' |
    outputs/csv_counts/program --delimiter ';' --header city
printf '1\teast\n2\twest\n' | outputs/csv_counts/program --delimiter "$(printf '\t')" --column 2
```

The first command prints

```text
"east,city",2
west;bay,1
```

Reports always use commas. Use plain `--merge` on these reports.
Pass `--merge --delimiter CHAR` to import counts from another tool
that uses a different separator.

## Choose a column

The first field is the default key. Use `--column N` to group by field N,
numbered from one. The number must be decimal digits representing 1 through
4294967295. Leading zeros are accepted. Combine this option with
`--fields N` in either order. Each option can appear once.
`--merge` remains a separate mode.

```sh
printf 'a,east\nb,west\nc,east\n' | outputs/csv_counts/program --column 2 --fields 2
```

```text
east,2
west,1
```

An empty field counts as a key. A missing column fails the record
with a message such as `record 2 field 3: selected column missing`.
When both checks fail, the record width diagnostic takes priority.

## Choose a column by name

Use `--header NAME` to look up a column in the first CSV record, then
count values from that column in the remaining records. For example,
the quoted heading below contains a comma.

```sh
printf 'id,"city,name"\r\n1,east\r\n2,west\r\n3,east' |
    outputs/csv_counts/program --header 'city,name' --fields 0
```

```text
east,2
west,1
```

Supply a nonempty UTF-8 name of at most 256 bytes. Matching compares
decoded bytes exactly, including case and spaces. Every heading must be
valid UTF-8 and fit in 256 bytes. The selected name must appear exactly
once. Other names may repeat. The decoder checks the complete header
before reporting a missing or duplicate name. For a duplicate it reports the
field number of the first repetition and where the name first appeared.

`--header` and `--column` are mutually exclusive. Either can appear
before or after `--fields`. The width check includes the header, so
`--fields 0` learns its width. Record numbering includes it too.
An empty input fails because there is no header. A valid header
without any data rows succeeds with empty output.

## Check the record width

With no arguments, records can have different numbers of fields. Use
`--fields N` to require exactly N fields or `--fields 0` to learn the
width from the first record. N consists of decimal digits from 0 through
4294967295. Invalid arguments produce a usage message and exit status 2.

```sh
printf 'a,1\nb,2\n' | outputs/csv_counts/program --fields 2
printf '"north\nbay",1\nsouth' | outputs/csv_counts/program --fields 0
# The second command exits with status 1 and empty stdout.
# stderr reports "record 2 field 2: expected 2 fields, got 1".
```

Record and field numbers start at one. The diagnostic identifies the first
missing or extra field after the [CSV decoder](../../docs/reference/csv.md)
finishes the record. A newline inside quotes belongs to the field. A blank
line has one empty field and a trailing comma adds an empty field. The
last record needs no newline. Without `--header`, empty input succeeds with empty output.

## Merge earlier reports

`--merge` reads two-column CSV reports and sums the counts for identical
keys. For example, combine two daily reports by concatenating their rows.

```sh
printf 'east,2\r\nwest,1\r\neast,3\r\n' | outputs/csv_counts/program --merge
```

```text
east,5
west,1
```

Each row must have exactly two fields. The second must contain only ASCII
digits and represent a positive count at most 18446744073709551615. Leading
zeros are allowed. A row with extra fields fails the width check before the
count is parsed. The sum for each key must also fit in a `u64`.

## Report the most frequent keys

Use `--top N` to print up to N rows, highest count first. Ties use
ascending decoded key bytes, including ties at the cutoff. N takes
decimal digits from 0 through 4294967295. Leading zeros are allowed.
The option can appear once, before or after grouping options or `--merge`.

```sh
printf 'city,id\nwest,1\neast,2\nnorth,3\nwest,4\n' |
    outputs/csv_counts/program --header city --top 2
```

```text
west,2
east,1
```

For a combined ranking, keep each input report complete and use
`--merge --top N` on their concatenation. Truncating the reports first
can discard the eventual winner. `--top 0` checks the entire input and
writes no rows. The same key, count and record limits apply for every N.

## Streaming limits

The program reads at most 1 KiB at a time through the standard input grant.
It checks the CSV grammar of every field and uses the selected field as a map key. Merge
mode keeps a copy of the key in fixed scratch space until its count arrives.
Width tracking requires no per-record allocation. By default each decoded field
can occupy up to 256 bytes. With `--header` or an explicit `--column`, even
`--column 1`, only the selected field in each data row has this size limit.
Other data fields stream through the decoder without being stored.
Header matching reuses the same field buffer and retains only the first two
matching column numbers. The map holds up to 1,024 distinct keys and a
64-bit unsigned count per key. A repeat at
capacity still increments its count. The sort copies at most 256 KiB of key
bytes and one offset pair and count per distinct key.
After counting, a positive limit of at most half the number of keys uses
a fixed-capacity priority queue with room for N counts and 256-byte keys.
Only its N survivors need output storage. Larger limits sort all keys
and emit the requested prefix. No allocation scales with an oversized N.

A short read preserves the parser state. At EOF the program finishes the
last record, sorts, then writes one row at a time through the standard
output grant. A slow pipe blocks the current write before the next row is
encoded. The reusable output buffer holds 537 bytes even when every key
byte needs escaping. Host runners may buffer standard streams separately.

Malformed CSV, width or count errors, non-UTF-8 keys, input failures and
exceeded limits produce a diagnostic on stderr and exit status 1 before
any rows are written. A failed read names the logical record and the first
byte still needed in that record, even when a quoted field spans lines.
For example, after `id,key` and a CR in the header, a failed read reports
`record 1 byte 8: input read failed`. The failed read leaves the LF
unconfirmed. An invalid read count also stops at the first unconfirmed byte.

A failed write names the row in
the sorted report, starting at one. For example, `output row 2: output
write failed` means the first row succeeded and some bytes of the
second may have reached stdout. When a custom sink reports short writes,
the diagnostic also gives the confirmed byte count for that row. The
command stops before the next row.

CSV syntax, field length, UTF-8 and grouping errors identify the logical record.
A new key beyond the group limit points to the selected field. Invalid UTF-8
in that field still reports an encoding error even when the table is full.
A merge overflow points to the count in field 2 that exceeded the limit.
Embedded line breaks inside quoted fields do not advance that number.
Syntax errors and oversized fields also give the one-based byte position
within the record, including the header. Quotes, delimiters and embedded
line breaks count toward this position. For a field that exceeds 256 decoded
bytes, it points to the input byte that produced the first excess byte.
A missing closing quote or LF at EOF points one byte past the last input byte.

The diagnostic includes the field number when known. With `--column`
or `--header`, malformed data can occur in a skipped field, so syntax errors
in data rows give only the record and byte position. For example, `a,"bad"x`
with `--column 1` reports `record 1 byte 8: unexpected byte after a closing CSV quote`.

```sh
printf 'a,ok\nb,"unfinished' | outputs/csv_counts/program
# stderr reports "record 2 field 2 byte 14: unterminated quoted CSV field"
./crank test applications/csv_counts/main.crk --backend all
python3 -m unittest tests.test_csv_counts
```

The pipeline acceptance tests split an escaped quote across two reads and
check the sorted counts on all four backends. They also put byte 257 of a
field at the start of the second read and expect status 1 with empty stdout.
On Linux with Python 3.10 or later, the native test withholds reads until
the pipe has less than one row of space left, then drains it and checks all
1,024 sorted rows, including a key repeated at capacity. Other hosts check
the same output without measuring pipe occupancy.
