# Repair the dispatch manifest

A parcel sorter sends one route ID per byte on standard input. Its log
exporter wraps lines using LF or CRLF and can also send a lone CR. The
sorter must ignore every CR and LF. Keep every other byte in input order,
including spaces. A consecutive run of the same route fills one batch.
A route that appears again after another route starts a new batch.

Repair `main.crk` so it compiles and handles both the old logs and these
exports. For the input `AA\r\nABBBA` the program must print
`parcels 7 batches 3` followed by a newline. Empty input prints
`parcels 0 batches 0` followed by a newline.

Keep the function signatures, existing tests and error propagation.
The manifest owns the route buffer. Pass that manifest to the reporter
once. Keep one generic batch counter for both byte and 16-bit labels.
Do not allocate a second copy of the routes.

Use the supplied compiler and reference. From this folder, with the
compiler on PATH, run

```sh
crank check main.crk
crank test main.crk --backend interpreter
printf 'AA\r\nABBBA' | crank run main.crk --backend interpreter
```

Explain what each diagnostic meant in your own words. What determines
the label type? Who owns the route storage before and after the call to
the reporter? How does the program handle a failure to allocate?
