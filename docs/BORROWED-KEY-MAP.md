# Borrowed-key map

Design, plus a prototype of the part the language can express today. A
borrowed-key map stores no copy of a key: each key points into storage that
outlives the table (an input buffer or an arena). An insert then costs no key
allocation and no key copy. The C word-count port works this way: its slots
hold `data + start` pointers into the input.

Status: [`core.span_map`](../core/span_map.uni) is a working prototype of
variant A below. Variant B (stored views) is design only.

## What the language allows today

| Need | Today |
| --- | --- |
| A view in a record or container | Rejected: E120, "Views cannot be embedded in records, arrays, or error unions". |
| A `ref T` in a field, Buffer or enum payload | Rejected ([borrowed lookup](BORROWED-LOOKUP.md)). |
| An owner that depends on another owner | Only for arenas: provenance summaries tie a Buffer to the Arena it was carved from, keep the arena alive through the child's cleanup and block `arena_reset` ([arenas](ARENAS.md)). |
| A view that depends on its origin | Locals, parameters and inferred-origin returns only. |
| A key moved in without a copy | `add_bytes_in` consumes a `Buffer(u8)`: no copy, but still one allocation per key ([map](MAP.md)). |

So a table cannot hold `[]u8` keys, and nothing ties the lifetime of an
ordinary owner to a view. A table can hold *positions*, which are plain
integers and need no lifetime rule.

## Variant A: span keys (prototype, no checker change)

A key is `(start, end)` into one source slice. The caller passes that slice to
every call; the table resolves spans against it.

| Call | Contract |
| --- | --- |
| `new(V, source: []u8, n) -> !SpanMap(V)` | Same bucket bounds as `core.map.new`. Records `source.len`. |
| `len(V, mut m) -> usize` | Entry count. |
| `increment(V, mut m, source, start, end, by: V) -> !V` | Counts `source[start..end]`. A new key stores two positions and its hash. `span out of range` unless `start <= end <= source.len`. |
| `get(V, mut m, source, key: []u8) -> !V` | Copyable `V`. `key` is any slice; `key not found` when absent. |
| `contains(V, mut m, source, key: []u8) -> !bool` | Bytewise lookup. |

Every call with a source whose length differs from the recorded one returns
`source mismatch`. Keys are raw bytes: nothing validates UTF-8, so this is a
byte-keyed table, not a `Text`-keyed one. Growth, bucket policy, hashing and
failure behavior are those of `core.map`. `add`, `set`, `update`, `take`,
`remove` and `_in` arena variants are not written yet; they follow the same
pattern.

### Lifetime rule

None is needed for memory safety. The table holds integers, every span is
bounds-checked against the slice passed to the call, and the length check
keeps stored spans in range. The table may outlive the source.

What is *not* enforced is identity: a caller can pass a different slice of the
same length, or mutate the source between calls. Lookups then compare against
the wrong bytes and cached hashes no longer match, so results are unspecified
but safe (no trap, no out-of-bounds read). Variant B turns that obligation into
a checked one.

### Interaction with arenas

The source can be any slice, including a view of an arena-backed `Buffer(u8)`
or `ByteBuf`. The existing view rules then apply to the caller: the arena
cannot be reset while that view is live. Resetting it after the view ends and
reusing the table is the unchecked identity case above. The table's own slabs
use the default allocator; `new_in` / `increment_in` would mirror
`core.map`'s arena variants with no new rule, since entries own nothing.

### Measured gain

Word count over the benchmark inputs, release native build, user-space
instructions from `perf_event_open` (two runs each, equal to within 10
instructions). Vocabulary is 20,000 words in both inputs.

| Input | Words | `core.map` | `core.span_map` | Change | C port |
| --- | ---: | ---: | ---: | ---: | ---: |
| medium | 100,000 | 42,601,057 | 36,482,933 | -14.4% | 25,906,546 |
| large | 1,000,000 | 328,443,297 | 326,529,050 | -0.6% | 258,383,808 |

The saving is per *insert* (one `Text` allocation, one copy, one UTF-8
validation, one release at teardown), about 350 instructions for each distinct
key. A hit saves nothing: `increment` already skipped the copy for a stored
key. The gain therefore scales with the share of distinct keys, and is
negligible once hits dominate. It closes about 37% of the gap to C on medium
and 3% on large. Resident memory also drops by one allocation per distinct key;
this was not measured. Wasm engines were checked for parity, not measured.

### Migrating word count

[`benchmarks/programs/word-count/spans.uni`](../benchmarks/programs/word-count/spans.uni)
is `examples/word-count.uni` with three lines changed: the import,
`new(u32, data, 1024)`, and `increment(u32, mut counts, data, start, pos, 1)`
in place of slicing a word. Output is identical on all four engines for every
word-count case. `examples/word-count.uni` is unchanged, so the benchmark
baseline is too. Switching the benchmark source is a one-line change in
`benchmark_programs.py` and should be measured with `bench_changed.py` on a
quiet machine first.

## Variant B: stored views (design only)

```text
// Proposed; not implemented.
type Entry(comptime V: Type) { key: []u8, hash: u64, value: V }
new(V, n) -> !ViewMap(V)
add(V, mut m: ViewMap(V), key: []u8, value: V) -> !void     // retains key's origin
increment(V, mut m: ViewMap(V), key: []u8, by: V) -> !V     // retains it on insert
get_ref(V, m: ref ViewMap(V), key: []u8) -> !ref V          // query not retained
```

The source is not passed again, a table can hold keys from several buffers,
and a stale or swapped source becomes a compile error.

### Rule the checker must enforce

A value of a type that contains a view is *view-bearing* and carries a set of
origin roots, like a local view does today.

1. **Retention.** A call that stores a view parameter into a `mut`
   view-bearing parameter adds the argument's roots to that binding. The
   summary is per function, as for arena stores.
2. **Outlives.** Every root must be declared before the table and stay live
   until the table's actual cleanup. A store into a table declared before the
   root is rejected, as arena stores into older bindings are.
3. **Freeze.** While the table is live each root is shared-borrowed: no
   mutation, growth, move, consuming call, `arena_reset` or destruction.
4. **Escape.** A view-bearing owner cannot be returned or moved out of the
   scope of any root, stored in another aggregate or captured by a deferred
   call. Returning it from a helper is allowed only when every root is a
   `ref` or view parameter, reported in the origin summary.
5. **Queries.** A parameter that is only hashed and compared adds no root, so
   a temporary can be used for lookup.

Rules 2-4 are the existing arena-owner rules with "arena" replaced by "any
stable origin"; rule 1 is the existing mutable-store summary extended from
allocation domains to view origins.

### Required features

| Feature | Where | Size |
| --- | --- | --- |
| View fields in records and Buffer elements, behind a view-bearing type class (not copyable into ordinary aggregates; E120 relaxed only for it) | `frontend.py` type classification, generic substitution | medium |
| Origin roots on owners; store summaries for `mut` parameters | `origins.py`, `arena_provenance.py` (generalize the domain lattice) | large; the main cost |
| Freeze and outlives checks against scheduled cleanup | `ownership.py`, `liveness.py`, post-drop check | medium |
| Layout of a `{ptr, len}` field; elements with no destructor | `backend_layouts.py`, C emitter, `direct_wasm.py`, interpreter cells | small to medium |
| IR verifier, private-field and export rules (never in the public ABI) | `ir_verify.py` | small |
| Conformance: accept and reject fixtures on four engines, sanitizer runs | `tests/` | medium |

The provenance generalization is the risk: arena provenance is already one of
the largest per-request compile phases (see the roadmap), and this widens its
lattice from at most eight arenas to arbitrary bindings.

### Expected gain over variant A

Small. The insert path is the same (no copy, no allocation). A hit would skip
the per-call length check and the bounds checks on the stored span, a few
instructions per lookup; an entry grows from two positions to a pointer and a
length, the same size. Variant B's value is the checked lifetime and keys from
several sources, not speed.

## Recommendation

Use variant A where one input buffer backs every key (word count, tokenizers,
config parsing over a retained source). Build variant B only when a workload
needs keys from several origins or the identity obligation proves error-prone;
its cost is dominated by the provenance work, not the table.

## Validation

`tests/test_span_map.py` builds the migrated word count and
[`tests/pass/span-map.uni`](../tests/pass/span-map.uni) for native, Clang Wasm
and Direct Wasm and runs them with the interpreter: 10 word-count cases
(including the five rejected inputs) and an API fixture covering growth through
rehashes, hits by an equal slice from another buffer, the empty span, range and
source-mismatch errors, and zero live allocations after cleanup.
