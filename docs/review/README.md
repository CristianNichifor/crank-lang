# Safety review package

This folder is for a reviewer who did not write the checks. It closes item F22 of
the [completeness checklist](../status/completeness.md) only when that reviewer
signs [the template](signoff-template.md) with no finding open.

## Scope

- Ownership: moves, partial moves, values that must be consumed, `Drop`.
- Origins: read-only views, stored views, redirected `mut` slices, arena and
  allocator origins.
- Cleanup: `defer`, destruction order, failure in the middle of construction.
- The `unsafe` border: what safe code can reach through `base:c` pointers and
  views made in `unsafe`, and what an `unsafe` block may assume.
- Four backends: the interpreter, native C through Clang, Clang Wasm and Direct
  Wasm, in debug and `--release` builds.

Out of scope: performance, the standard library's design, tooling, and
everything [the threat model](threat-model.md) lists as not promised.

## The claim under test

1. A program the checker accepts, with no `unsafe` block and no C import, has no
   memory error: no read or write outside live storage of the right type, no
   use after release, no double release, no data race.
2. Such a program gives the same output and the same outcome (success, typed
   failure, or the same trap code) on all four backends.
3. Every owner is destroyed exactly once, in the order SPEC.md gives.

## What counts as a finding

A program the checker accepts, without `unsafe` and without a C import, that
shows one of these:

- a stale access: a read or write through a view, slice, id or reference whose
  storage was moved, grown, replaced, released or left its scope;
- a write to read-only bytes;
- a drop that runs twice, or does not run, or runs in another order than
  SPEC.md says;
- a backend disagreement: different output, or a trap on one backend and none on
  another, or different trap codes. A stack that runs out at different depths
  is excluded only beyond the limits of the threat model.

Also a finding: a sound program that only `unsafe` text in `core:` or `base:`
makes unsound, and a rule in [rules.md](rules.md) that contradicts SPEC.md.

Not a finding: a correct program the checker refuses (report it as a usability
note), a missing feature, a slow build.

## How to report

Send one `.crk` file per finding, as small as you can make it, plus:

- the exact command, for example `./crank run --backend wasm stale.crk`;
- the commit hash (`git rev-parse HEAD`);
- what you saw and what the claim says you should have seen.

Each finding becomes a fixture before it counts as closed:

- a program that must be refused becomes `tests/reject/<name>.crk`, with its
  E-code in the first line (`// expect: E172`);
- a program that must run becomes a pass fixture in `tests/pass/` or a unit
  test, run on every backend.

## Files

| File | Content |
|---|---|
| [threat-model.md](threat-model.md) | What is promised and what is not |
| [rules.md](rules.md) | Index of the rules in SPEC.md with their E-codes; draft text for `unsafe` |
| [howto.md](howto.md) | One command per backend, the sanitizer build, the fuzzers |
| [attack-ideas.md](attack-ideas.md) | Areas the internal review did not cover |
| [signoff-template.md](signoff-template.md) | What the reviewer fills in at the end |
| `docs/status/safety-review.md` | The internal review: findings 1 to 8, the areas table, the counts. On branch `docs/safety-review` until it lands |
| `tools/review/` | The random-program generators and the memory model of the internal review |
