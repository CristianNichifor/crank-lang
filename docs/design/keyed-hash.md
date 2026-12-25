# Keyed table hash: the seed of core maps

Status: proposal.

- Not built: a keyed map. `core:map` keeps `hash_bytes_unstable`, a multiply-mix with a fixed seed:
  the owner chose option A for it on 2026-12-25. A keyed map (option C) may come later as a type of
  its own.

The layout and the speed of `core:map` are decided and not part of this page.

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
