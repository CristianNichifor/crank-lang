# Keyed table hash (design note)

Status: partly landed. `hash_bytes_unstable` is a seeded multiply-mix with a
fixed default seed and tables pick a bucket with `hash & (buckets - 1)`. The
host seed, per-table keys and the keyed finalizer below are still proposals, so
the collision attack in the next section still applies to the fixed seed.

## Problem

`core.map`, `core.set` and the config tables bucket keys with
`hash_bytes_unstable` ([core/text.crk](../../core/text.crk)): a public function
with public constants (originally the fold `h = (h * 31 + byte) % 1000000007`).
The function and its constants are public, so anyone who controls keys can
choose a set that lands in one bucket for every table size
([examples/map-words.crk](../../examples/map-words.crk) does it for sizes up to
64). Each operation then scans one O(n) chain and n inserts cost O(n^2).
For a config file or any parsed input this is a denial-of-service path.
Growth does not help: doubling keeps colliding keys together.

## Proposal

Replace the fold with a keyed hash and give every table its own key.

1. **Function.** SipHash-1-3 over the key bytes with a 128-bit key (the
   choice of Rust's `HashMap` and CPython's `str` hash). It is a
   keyed PRF: without the key, an attacker cannot predict buckets, so
   crafted collisions degrade to chance. It needs only u64 add, xor and
   rotate, all of which exist in every backend. Wrapping arithmetic is
   required, so it needs `core`-only wrapping helpers (`pub(package)`,
   like the non-validating slice copies) rather than the checked operators.
2. **Key source.** One process key, drawn once from the host: `getrandom`
   on native, `crypto.getRandomValues` through a new `env.random` import
   on Wasm. Each table mixes the process key with a per-table counter so
   one leaked bucket layout does not expose other tables.
3. **Table field.** `Map`/`Set` store their 128-bit key; `rehash` reuses
   it, so a table's own layout stays consistent across growth.
4. **Key policies.** User `keypolicy` hashes keep their `-> u64`
   contract; the table applies a keyed finalizer (one SipHash round over the
   policy's u64 and the table key) before `% buckets`, so weak user hashes
   also get collision resistance against chosen inputs, though not against
   equal policy hashes.

## Determinism and parity

- Interpreter, native, Clang Wasm and Direct Wasm must agree on observable
  output. Bucket order is already unspecified and not observable through
  the public API, so differential tests are unaffected as long as no
  program prints iteration order. Audit iteration APIs before landing.
- Reproducible runs (tests, benchmarks, `tools/bench/bench_changed.py` instruction
  counts) need a fixed key: `UNI_HASH_SEED=<hex>` on the host side, which
  also lets a fuzzer replay a failure. Without it the key is random.
- Freestanding profiles have no entropy import. They take the key from the
  embedder at instantiation or fall back to a documented fixed key, with the
  O(n^2) worst case stated in their contract.

## Cost

SipHash-1-3 costs a few cycles per byte plus a fixed finalization, more than
the current fold for short keys. Measure with `tools/bench/bench_changed.py` on the
config-arena and map suites before landing; if short keys regress
measurably, keep the keyed finalizer over a faster unkeyed fold (option 4
applied to all keys) and accept weaker guarantees, documented as such.

## Measured cost of the seeded hash

Executed instructions against the byte fold, one deterministic run each:

| Workload | Before | After |
| --- | ---: | ---: |
| word-count medium, Direct Wasm | 147628814 | 131341126 |
| word-count medium, Clang Wasm | 100834747 | 98505220 |
| word-count medium, native (`perf_event_open`, user instructions) | 42600833 | 37245573 |
| borrowing round, Direct Wasm | 4408 | 4258 |
| borrowing round, Clang Wasm | 1292 | 1355 |

Internal functions are emitted as `static inline`, so Clang still inlines
`get_ref` and the hash into the borrowing loop in both columns. The 63
instructions left on Clang Wasm (4.8%) are not an inlining or folding loss, and
this hash cannot remove them:

- **42 are the hash itself**, 14 for each of the three lookups in a round.
  The key bytes never reach memory in either build. Clang reduces the fold over
  a four-byte key to one polynomial and a single `i64.rem_u` (about 14
  instructions), while two multiply-mix steps over the assembled word take
  about 28. The count weighs the remainder as one instruction, so it understates
  the fold. Measured with 8192 buckets, where neither hash collides: 1292 ->
  1334.
- **20 are bucket layout.** The fold happens to be a perfect hash for the 64
  sequential benchmark keys in 128 buckets (1.0 key comparisons per lookup);
  a mixed hash gives the expected 1.2, and each extra comparison costs about
  33 instructions.

Dropping the second mix step would save 7 instructions per lookup, but the
last bytes of a four to seven byte key would then reach only the high bits of
the hash, which small tables never read. A seed chosen to place these 64 keys
without a collision would fit the benchmark, not the hash.

## Not in scope

No change to table layout or `KEY-POLICIES`. Ordered or persistent hashing stays out of the core library.
