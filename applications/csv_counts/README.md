# Count CSV records by their first field

Pipe a headerless CSV stream into `csv_counts`. Each output row gives a key and
its record count, ordered by the decoded UTF-8 bytes of the key. Keys are
case-sensitive. Empty keys count, and a header would count as data.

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

The program reads at most 1 KiB at a time through the standard input grant.
It validates every CSV field, retaining only the first field of each record
as a map key. Each decoded field can occupy up to 256 bytes. The map holds up
to 1,024 distinct keys and a 64-bit unsigned count per key. A repeat at
capacity still increments its count. The sort copies at most 256 KiB of key
bytes and one offset pair and count per distinct key.

A short read preserves the parser state. At EOF the program finishes the
last record, sorts, then writes one row at a time through the standard
output grant. A slow pipe blocks the current write before the next row is
encoded. The reusable output buffer holds 537 bytes even when every key
byte needs escaping. Host runners may buffer standard streams separately.

Malformed CSV, non-UTF-8 keys, input failures and exceeded limits produce a
diagnostic on stderr and exit status 1 before any rows are written. A write
failure can leave a prefix on stdout.

```sh
printf 'a,ok\nb,"unfinished' | outputs/csv_counts/program
# stderr contains "unterminated quoted CSV field"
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
