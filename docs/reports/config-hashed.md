# Hashed configuration parser

[`config_hashed`](../../benchmarks/config-hashed/config_hashed.crk) parses the same
[configuration format](config-format.md) as `config_linear` and returns the same
`ParseResult`, entries in source order, diagnostics, spans and digest. Only
duplicate detection changes: instead of scanning every prior entry it keeps a
parser-local `Map(usize)` ([`core.map`](../reference/map.md)) from the composite key
`section + NUL + key` to the entry's position. Section and key names are ASCII and
never contain NUL, so the pair is injective and the bytes are valid UTF-8.
[`config_linear`](../../benchmarks/config/config_linear.crk) is the linear reference.
Both are inputs of the benchmarks since 2026-12-25; programs use `core:config`,
which was the [arena parser](config-arena.md).

[Program](../../benchmarks/config-hashed/config-hashed-report.crk): the same report program with the
import swapped. On the [sample](../../examples/config/sample.cfg) it prints
`entries 5 section-bytes 20 key-bytes 27 value-bytes 34 digest 59794`, and on the
[duplicate sample](../../examples/config/malformed.cfg) `error duplicate-key bytes 41 45`.

## Order, ownership and failure

For each pair line, after the whole line has been validated: build the composite
bytes, `Map.add` (UTF-8 check, hash, bucket scan) and report `duplicate-key` with
the key's span **before** the entry's section, key or value is copied or decoded;
then copy section and key, decode the value and append the entry. The index is a
local of `parse`: it is dropped on every return, success or error, before the
result leaves the call, and no partial output exists. `allocation failed` from any
step is the existing error and discards everything.

Honest differences from the linear parser, none visible in a successful result:

- **Memory.** The index adds a composite temporary and a second owned copy per
  accepted entry, bucket slabs, and rehash scratch. An allocation failure can
  therefore occur earlier than in the linear parser; **no equal memory budget is
  claimed.**
- **Duplicate versus allocation failure.** The composite temporary is allocated
  before the duplicate check, while the linear parser reports a duplicate without
  allocating. Under a tight allocation budget this parser can therefore return
  `allocation failed` for a line where the linear parser reports `duplicate-key`.
  Precedence of every other diagnostic is preserved: whole-input UTF-8 validation
  still comes first, and a line's syntax and escape errors are found by the line
  scan before any composite is built, so they are never replaced by an
  allocation failure on that line.
- **Order of allocations.** The map insert (including any growth) happens before
  the entry's own allocations. A failure after the map insert simply drops
  everything.
- **Cost.** Expected O(1) per entry with an unstable, non-cryptographic hash and
  growth at `count >= 2 * buckets`; a bucket-sharing input can still be O(n) per
  line and O(n^2) in total, as documented for the map. Each pair also pays an
  extra UTF-8 validation of the composite.

The index starts at 8 buckets and doubles in place up to the map limit.
