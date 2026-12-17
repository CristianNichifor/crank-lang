# Carrying valid text through types (design)

Status: parked 2026-12-17 — saves at most 0.81% on word-count; the map path is the larger gap.

Status: proposal only; nothing here is implemented. Evidence labels as in
[distinct types](distinct-types-design.md): **cited** (file in this tree),
**measured** (command below), **estimate**, **proposal**.

## 1. Problem

word-count runs at 1.045x the C port's instructions. `core:map` validates
UTF-8 on every insert (`append`, core/map.crk:240) and on `update`
(core/map.crk:366); lookups never validate (core/map.crk:119). word-count
already rejects every byte outside 33..126 while it scans a word
(examples/word-count.crk), so the map re-proves a fact the program holds.
`core:text` (core/text.crk:21, 41), `core:text_intern` (:103), `core:path`
(:114) and the three `core:config` parsers validate their input the same way.
Nothing in the type system says "these bytes are valid UTF-8" except the owned
`text.Text` and the static `str`; neither fits a word borrowed from input.

## 2. Measurements (measured)

Command: `python3 probe.py DIR word-count`, the perf probe pointed at a copy of
this tree at 6d07b1a3 with one change per variant. Medium input, instructions.

| Variant | Native | vs C | Clang Wasm cost | Direct Wasm cost |
| --- | ---: | ---: | ---: | ---: |
| Today (map validates new keys) | 21,744,464 | 1.045 | 70,344,530 | 78,798,199 |
| A: no validation in `append` | 21,568,626 | 1.037 | 69,847,162 | 77,769,271 |
| B: A + validate whole input once | 21,857,034 | 1.051 | 71,703,084 | 82,067,205 |
| C: A + caller validates every word | 23,313,052 | 1.121 | not run | not run |

- Validation costs word-count **175,838 native instructions (0.81%)**, about
  19% of its 944,036-instruction gap to C; 0.71% on Clang Wasm, 1.31% on
  Direct Wasm.
- Today's placement is already the cheapest of the simple ones: the map
  validates only distinct keys. Validating the whole input up front (B) costs
  more than today, and asking the caller for valid keys per call (C) costs 7%.
- So the saving needs validity to come out of the scan the program already
  does, not from a second pass at any other point.

## 3. Options

### O1. Owned `Text` as the map key

`text.Text` exists with checked construction. A key would need an
allocation and a copy per lookup, which is far worse than C. **Reject** for
keys; `Text` stays the owned form.

### O2. A valid-text view: `utf8.Valid` (proposal)

`pub distinct type Valid = []u8 { unwrap }` in `core:utf8`, with `wrap`
private to the module, so every `Valid` was checked by one audit point
(distinct types F8, SPEC.md "Distinct types"). Constructors:

- `utf8.check(bytes) -> Error!Valid`: the full validation, as now;
- `utf8.slice(v, start, end) -> Error!Valid`: O(1), fails unless both cuts
  fall on a scalar boundary (the byte at each cut is not `10xxxxxx`);
- a string literal where `Valid` is expected costs nothing, as for `[]u8`
  (SPEC.md "String bytes"): `str` is valid by construction;
- producers that validate while they scan, e.g. a whitespace splitter that
  yields `Valid` words and fails on a byte the program would reject anyway.
  word-count's own loop becomes this call, so its per-byte test is the
  validation and the map's is gone.

Consumers take the key through one static trait method rather than per-type
names (`add_valid`, `get_valid`): `trait Utf8Key { fn valid(self) ->
utf8.Error!utf8.Valid }`, implemented by `[]u8` (validates) and `Valid`
(returns itself, erased to nothing). Map functions call it only on the insert
path, as today, so plain `[]u8` callers keep today's cost exactly and
`Valid` callers drop it. Lookups keep taking any key.

Fit with decisions:

- Needs E402 lifted for one base: a read-only `[]u8`. The distinct type
  then follows view rules (borrow, no storage past its source). `mut []u8`
  stays excluded, since a write would break the invariant. Erasure before IR
  is unchanged, so all four backends agree with no backend work.
- No backwards compatibility before 1.0: `core:map` signatures change in place.
- Qualified calls (`utf8.check`, `Valid.unwrap`) keep the conversion visible.
- SPEC.md "UTF-8 library boundary" says validation "does not introduce a Text
  type"; that sentence changes.

Cost (estimate): checker change for view bases S-M; `core:utf8` additions and
the splitter S; `Utf8Key` and map signatures S; the same in `text`, `path`,
`text_intern`, `config` M; tests on all backends M. About 2 to 3 days.

### O3. Validity as an optimizer fact

Track "every byte of `data[start..pos]` is below 128" from the scanning loop,
like range facts drop bounds checks (numerics-design, "Checks are dropped only
by proof"), and drop `utf8.validate` when the fact reaches the call. Nothing
changes in source. But the fact is about every element of a range built by a
`while` loop, then carried through a slice, a call and inlining into a
generic library function. That is loop-invariant and interprocedural
reasoning well beyond today's index facts, and the result is invisible: a
small edit to the loop silently restores the cost. **Reject** for now
(estimate L-XL, and against "nothing hidden").

### O4. Unchecked entry points

`map.add_unchecked` under `unsafe`. Per-function names, an `unsafe` block in
ordinary text code, and a wrong call corrupts the "stored keys are valid"
invariant the lookups rely on (core/map.crk:304). **Reject.**

## 4. Recommendation

Build O2, in this order: (1) `Valid` with `check`, `slice` and literals;
(2) `Utf8Key` on the map insert path; (3) a validating whitespace splitter
and word-count rewritten on it; (4) `text`, `path`, `text_intern`,
`config`. Expected gain on word-count is at most the measured 175,838
instructions (1.045x to 1.037x, estimate assumes the splitter costs no more
than today's per-byte test). It does not close the gap alone; the other 81%
is elsewhere in the map path. Measure step 3 before steps 4 and later.

Do not make `Valid` the only key type: variant C shows a 7% loss for a
caller that validates each word itself.

## 5. Open questions for the owner

1. Lift E402 for read-only `[]u8` bases only, or for every read-only view?
   Recommended: `[]u8` only, until a second use appears.
2. Name: `utf8.Valid`, or a builtin `text` view beside `str`? Recommended:
   `utf8.Valid`, a library type with no new syntax.
3. Should `str` convert to `Valid` implicitly (literals only, as for
   `[]u8`) or only through `utf8.of(s)`? Recommended: literals only, same rule.
4. Is a 0.8% gain on one benchmark worth 2 to 3 days now, or should this wait
   for the map path work that owns the rest of the gap? Recommended: after the
   map path, unless the text and config users show validation in a profile.
