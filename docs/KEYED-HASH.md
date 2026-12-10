# Keyed table hash (design note)

Status: proposal. Hashing semantics are unchanged on `dev`.

## Problem

`core.map`, `core.set` and the config tables bucket keys with
`hash_bytes_unstable` ([core/text.uni](../core/text.uni)): a fixed fold
`h = (h * 31 + byte) % 1000000007` from `h = 7`, then `hash % buckets`.
The function and its constants are public, so anyone who controls keys can
choose a set that lands in one bucket for every table size
([examples/map-words.uni](../examples/map-words.uni) does it for sizes up to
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
   required, so it needs `core`-only wrapping helpers (`export(core)`,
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
- Reproducible runs (tests, benchmarks, `bench_changed.py` instruction
  counts) need a fixed key: `UNI_HASH_SEED=<hex>` on the host side, which
  also lets a fuzzer replay a failure. Without it the key is random.
- Freestanding profiles have no entropy import. They take the key from the
  embedder at instantiation or fall back to a documented fixed key, with the
  O(n^2) worst case stated in their contract.

## Cost

SipHash-1-3 costs a few cycles per byte plus a fixed finalization, more than
the current fold for short keys. Measure with `bench_changed.py` on the
config-arena and map suites before landing; if short keys regress
measurably, keep the keyed finalizer over a faster unkeyed fold (option 4
applied to all keys) and accept weaker guarantees, documented as such.

## Measured so far

Tables now pick a bucket with `hash & (buckets - 1)`; bucket counts were
already powers of two, so layouts and stored hashes are unchanged.

A seeded multiply-mix written in today's checked language was tried and
rejected. Without a wrapping multiply or a word load it packs seven bytes per
word and mixes two 32x32 products, which costs more than the fold on short
keys: the borrowing workload rose from 1292 to 2504 executed instructions on
Clang Wasm and from 4408 to 4588 on Direct Wasm, and medium word-count rose
12% on Clang Wasm. A faster keyed hash therefore needs `core`-only wrapping
`u64` arithmetic and an unaligned little-endian word load in every backend
first, plus the host seed import above.

## Not in scope

No change to `hash_bytes_unstable`, table layout or `KEY-POLICIES` in
this branch. Ordered or persistent hashing stays out of the core library.
