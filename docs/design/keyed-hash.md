# Keyed table hash: the seed of core maps

Status: proposal.

- Not built: a keyed map (option C). Its [design](#design-of-option-c) is ready, and the owner decided on
  2026-12-25 to build it with the first server that needs it. `core:map` keeps `hash_bytes_unstable`, a
  multiply-mix with a fixed seed (option A).

The [repair of removal](#4-what-the-hash-does-not-solve) in `core:map` is built. The layout and the speed of
`core:map` are decided and not part of this page.

## Problem

`hash_bytes_unstable` ([core/text.crk](../../core/text.crk)) and its seed are
public, and each of its steps can be run backwards. So anyone can compute keys
that agree in the 32 hash bits the map uses. `core:map` then walks past all of them.
Measured on 2026-12-24, native release, distinct keys of eight ASCII bytes. The
counts include making the keys:

| Keys in the map | Ordinary keys, instructions | Chosen keys, instructions | Chosen, time |
| ---: | ---: | ---: | ---: |
| 4,000 | 9 million | 228 million | 0.02 s |
| 16,000 | 36 million | 3,417 million | 0.3 s |
| 64,000 | 143 million | 53,752 million | 3.8 s (ordinary: 0.015 s) |

This is a risk when a stranger chooses the keys, can send many of them, and
others wait for the program: a server that maps names from a request. It is no
risk for a compiler, a build tool or a program over its user's own files. No
program in `applications/` that serves a network uses a map today.

## What others do

- **Rust**: `HashMap` uses SipHash-1-3 with a random seed, against such keys; a
  program can choose another hasher ([std](https://doc.rust-lang.org/std/collections/struct.HashMap.html)).
- **Go**: each map has its own random seed
  ([runtime source, 1.24](https://github.com/golang/go/blob/go1.24.0/src/internal/runtime/maps/map.go)).
- **Zig**: `StringHashMap` uses Wyhash with seed 0; a program can pass its own
  context ([std source, 0.14.1](https://github.com/ziglang/zig/blob/0.14.1/lib/std/hash_map.zig)).

## A random seed alone does not help

The present function lets differences cancel, whatever the seed is. We made
65,536 keys of 256 printable ASCII bytes from 16 blocks with two forms each. For
five random seeds they had only 641 to 1,618 different hashes, and the largest
group with one hash had 1,024 to 4,096 keys (counted with a Python copy of the
function that gives the same values). A secret seed needs a function made
for it, such as SipHash. This corrects the older plan to keep the function and
seed it (parity audit S3).

## Options

| | Option | Cost | Risk |
| --- | --- | --- | --- |
| A | Keep the fixed seed and say who must not use it | none; every run and every host gives the same result | a server author overlooks the note |
| B | A random seed in every map, same function | every program with a map needs the `random` right and the `env.random_fill` import; freestanding builds have no source; runs no longer repeat exactly | does not stop the attack |
| C | A second, keyed map that the caller asks for, with SipHash-1-3 and a 16-byte key as an argument | only its users pay: 125 instead of 12 instructions for a key of 8 bytes, 146 instead of 21 for 16 (measured, native, loop included) | two maps to choose from |

In C the key is a plain argument. A server fills it with `random.fill`, which
exists on all hosts that grant it. A test passes a fixed key and repeats exactly.
No global state and no hidden right are needed.

## Recommendation

**A now, C with the first server that keeps a map of names from strangers, B
never.** Until then such a program can limit the number of keys (4,000 chosen
keys cost 0.02 s) or use `core:ordered_map`, which has no hash: 64,000 of the
same chosen keys, as `u64`, took 0.05 s there.

What it takes: for A, one paragraph in [map.md](../reference/map.md). For C, a
SipHash function (about 40 lines; a trial gave CPython's results for three
lengths), a way for the map code to serve both hashes without a copy of it or a
cost for the present map, tests with a fixed key on four backends, and an
instruction count that shows no change for programs without it.

## Design of option C

Prototype of 2026-12-25 on 093c170b, outside the tree. It passed the published
SipHash-2-4 vector (with those round counts, in a Python model), equals CPython
3.14 for 1 to 299 bytes under three keys (same model), and equals the model for
0 to 69 bytes on all four backends in Crank.

### 1. One table, two hashes

The internal functions of `core:map` (`lookup`, `probe`, `append`, `delete`)
already take the 32 hash bits as an argument. Only the exported functions compute
them. So a second module can compute other bits and call the same table.

| Candidate | Compiles today | Programs that use `core:map` | Verdict |
| --- | --- | --- | --- |
| `core:keyed_map` over the internals of `core:map`, made `pub(package)` | yes, 80 lines | 37 of 37 test programs: same Direct Wasm file, same C except source positions and names numbered by position | **recommended** |
| A hasher as generic parameter: `Table(V, H) where H: Hasher`, with `core:map` as a wrapper | yes | C and Direct Wasm change in 20 of 37. 1,000 keys: native instructions equal, Direct Wasm +0.7 to +3.1%, native program +15 to +18% bytes | no: a cost for `core:map`. Without the wrapper every `map.Map(V)` needs a second argument; a generic alias is not in the language (E002) |
| `keypolicy` with a secret | no: E184, the hash takes only the key; E120 for a `[]u8` key | none | needs a compiler change (state for a policy); not needed |
| A key type that holds its hash, over `core:key_map` | yes | none | too dear for text: every lookup must own its key. 16 bytes, native: insert 1,102 and lookup 326 instructions, against 356 and 195. Good for plain keys, see 2 |

Errors stay clear: calling an internal function from a program is E204, a
`map.Map` passed to `keyed_map.get` is E360 and names both types. One is poor:
`new` without the secret reports E111 at the first argument, not the missing one.

### 2. The interface

```crk
let source = random.access(ref system)
let secret = try siphash.fresh(source)                          // once, in main
mut names = try keyed_map.new(u32, mut heap, secret, 0)
try keyed_map.set(mut names, header, 1)
let fixed = try siphash.secret([16]u8 { repeat 7 })             // in a test
```

- **Names**: `core:siphash` (`Secret`, `fresh`, `secret`, `hash`) and
  `core:keyed_map` with the calls and errors of `core:map`. `take_ordered` stays
  out: each call scans the whole index, whatever the hash.
- **The key** is a `siphash.Secret`: two private words, copyable, called "secret"
  so that nobody takes it for a map key. A literal is refused (E206).
- **Zero key**: `fresh` fills and builds in one call, so a program cannot forget
  the fill. `siphash.secret(bytes)` fails for all zeros (`ZeroKey`) and for any
  length but 16. It cannot see that another constant is public: review must.
- **No randomness**: `fresh` returns the errors of `random.fill` (`RandomUnavailable`,
  `RandomNotAllowed`, `Failed`). There is no fallback; a server stops. The import
  `env.random_fill` appears only in a program that calls `fresh` (checked on both
  Wasm backends), and `siphash.hash` builds in a freestanding module.
- **Order**: insertion order until the first removal, as in `core:map`. It never
  depends on the secret, so output repeats exactly and tells a client nothing.
- **Keys**: UTF-8 text, as in `core:map`; other bytes are `invalid UTF-8`. The
  table marks removed keys with bytes that text cannot have, so raw bytes need
  another layout. For numbers, addresses and other plain keys,
  `core:key_map` works today with a small record of the value and its
  `siphash.hash`; the policy returns the stored hash. That is a documented
  example, not a third map.

### 3. One secret for a program

One, made in `main` and passed down. [Rust's trouble with equal seeds](https://github.com/rust-lang/rust/issues/36481), a
map copied into a smaller one in hash order, cannot happen: a walk gives
insertion order. The hash never leaves the map. A program that wants
another secret for one map passes another one; the map stores it (16 bytes).
Go's seed for each map would need the random right wherever a map is made.

A map cannot be cloned (`clone` takes a buffer or a slice, E103). A copy is a new
map and a loop, and `new` asks for the secret: the same one is fine. To change
the secret of a long-lived map, copy it into a new one.

### 4. What the hash does not solve

- **Removal had its own attack, also with a perfect hash. Repaired in `core:map`.**
  When the key slab is full and half of it is removed keys, `compact` moves the live
  ones down. It found each entry by where its key *starts*, in the index as scratch
  space, and whoever chooses the key lengths chooses those places. Measured: 24,576
  keys of 4 bytes between 7,808 removed keys of 256 (2 MB sent), then one insert:
  5,024 million instructions, 0.6 s. Now a key of four bytes or more lends its
  first four to the number of its entry while the entry keeps those bytes, and a
  shorter key waits in its entry whole. So `compact` is linear for any lengths,
  needs no memory and leaves the index alone: 2.6 million. `core:keyed_map` gets this
  with the shared code. The prototype's `make_room`, a copy into a second slab, is
  not needed: under a memory limit it could fail where `core:map` compacts in place.
- **A map at its memory limit.** When the key slab cannot grow, an insert without
  room compacts for any number of removed bytes. A caller who removes and inserts
  one short key in turn then makes each insert walk the whole map. The limits below bound it.
- **Number and length of keys.** The hash makes the work linear, not the memory
  small. The server tests `keyed_map.len(m)` and `key.len` before it inserts and
  answers 4xx or drops the oldest. No limit argument in `new`: only the caller
  knows the answer, and lookups need none.
- **Request arena.** Growth leaves old slabs behind until the reset. 1,000 keys of
  16 bytes took 115,008 bytes, and 73,360 with room asked for in `new`; 32 keys
  3,664 and 2,432. Give the arena a size, pass the limit to `new`, and treat
  `OutOfMemory` as "request too large". With at most about 100 names in a request,
  `core:map` and that limit are enough: about 5,000 comparisons at worst
  (calculated).
- **Listener** (`listener-design.md`, in another branch): its table is
  an array of N places, found by number. It has no hash and needs none.
  `--client-idle` and N bound what one client holds. A program that counts by peer
  address needs the record of section 2 and a limit on addresses.

### 5. Measured cost

User instructions for each key, release builds, `u32` values, making the keys
taken off. The map starts empty, so inserts include growth. 64,000 keys; with
1,000 the figures differ by at most 7%.

| Key bytes | | Native, map → keyed | Clang Wasm | Direct Wasm |
| ---: | --- | ---: | ---: | ---: |
| 8 | insert | 189 → 304 | 621 → 817 | 627 → 1,034 |
| 8 | lookup | 58 → 170 | 150 → 474 | 267 → 628 |
| 16 | insert | 200 → 340 | 762 → 988 | 693 → 1,149 |
| 16 | lookup | 68 → 195 | 170 → 551 | 325 → 736 |
| 64 | insert | 281 → 533 | 1,569 → 2,144 | 1,089 → 1,839 |
| 64 | lookup | 121 → 362 | 1,722 → 2,414 | 673 → 1,378 |

Chosen keys of 8 bytes, inserts only, million instructions, same method:

| Keys | Native, map → keyed | Clang Wasm | Direct Wasm |
| ---: | ---: | ---: | ---: |
| 4,000 | 291 → 2.3 | 794 → 3.3 | 1,011 → 4.1 |
| 16,000 | 4,627 → 9.0 | 12,680 → 13.1 | 16,148 → 16.5 |
| 64,000 | not run → 35.9 | not run → 52.3 | not run → 66.1 |

A program with one keyed map is larger than with one `core:map`: native 43,400
against 36,264 bytes, Direct Wasm 11,481 against 9,097.

### 6. Steps

| | Step | Proof |
| --- | --- | --- |
| K1 | `core:siphash` | vectors from CPython and the 2012 paper on four backends, each length 0 to 69; `ZeroKey`, `KeyLength`; no random import without `fresh`; freestanding build |
| K2 | `core:keyed_map`, `pub(package)` in `core:map` | generated code of all `core:map` users as in 1; random operations against `core:map` on four backends; owning values, every failed allocation, sanitizers; instruction ceilings for the chosen keys; the removal case is a test of `core:map` |
| K3 | Reference pages, the plain-key example, the limits of 4, a warning in [map.md](../reference/map.md) | documentation tests |
| K4 | First user: the server that keeps names from strangers | its load test with chosen keys |

K1 merges alone. No step needs a compiler change. Not proven yet: failed allocations, sanitizers, Windows and macOS.

### 7. For the owner

1. Build K1 to K3 now, or with the first server that needs them? Decided: with it.
2. Repair removal in `core:map` as well? Decided and built: layout, lookup speed and
   seed stay.
3. Is UTF-8 text enough for the keyed map at first? Recommended: yes.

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
