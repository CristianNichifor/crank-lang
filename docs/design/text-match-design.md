# `match` on text (design)

Status: **proposal**, 2026-12-24. Nothing is built.

**Recommendation.** Let the literal arms of `match` be strings when the value is a `str` or a `[]u8`. It adds no new kind of
arm and no new backend work: it becomes the comparisons that programs write by hand today.

## 1. Why

```text
if text == "as" { return Word.As }           // written today
if text == "fn" { return Word.Fn }

match text {                                 // proposed
    "as" { return Word.As }
    "fn" { return Word.Fn }
    "true", "false" { return Word.Boolean }
    _ { return Word.Other }
}
```

- The formatter compares text with a literal on 110 lines, 78 of them in its table of words. That table is grouped by length by
  hand, to be fast.
- Elsewhere the need is small: 37 such lines in `applications/`, `core/` and `base/`, 18 of them in tests. Commands and options of `kv` and `search` are the
  typical case.
- The compiler finds a word that is listed twice. In a chain of `if` the second one is silently dead.

This is a convenience, not a missing ability. It ranks below [errors that carry data](error-data-design.md).

## 2. The rules

- **Value:** `str` or read-only `[]u8`. For a `Buffer(u8)` write `match view(b)`. It is evaluated once.
- **Arms:** string literals, several in one arm if wanted, in any order. The rules of a literal are those of `==` today.
- **`_` is required** (E702), since no list of texts is complete.
- **A text listed twice** is E701, also when it is spelled with other escapes.
- **Mixing** strings with numbers or variants is E701.
- **Comparison** is byte by byte. No ignored case, no Unicode normalisation, no locale.
- **Borrowing:** the value is read only until an arm is chosen. The arm may then change or move what it was read from.
- **Left out:** prefixes, ranges, patterns, guards, and names bound to parts of the text. `match` stays a statement.

Today such an arm gives `E002 Expected an identifier`, and `match` on a `str` is E704. No valid program changes its meaning.

## 3. How it is compiled

1. Group the literals by length and test the length once.
2. Within a group compare the bytes, as `==` does now. This finds the number of the arm.
3. Run that arm with the integer `match` that exists.

Each body is emitted once. Everything happens before the backends, so all four get it from the same code. A tree of
byte tests could follow if a measurement asks for it.

## 4. Slices and limits

1. Parser, checker, lowering, `crank fmt`, the editor server, SPEC.md, tests on all backends.
2. Use it in the formatter and in the commands of `kv`.

Bars: programs without it give identical C and Wasm; the word table of the formatter takes no more instructions than its version by
hand; no budget is raised.

The formatter written in Crank must learn each new form too, because its test compares it with `crank fmt`.

## 5. Decisions for the owner

| Id | Question | Recommendation |
| --- | --- | --- |
| TM-1 | Build this? | Yes, after errors with data |
| TM-2 | `[]u8` as well as `str`? | Yes. Parsers work on `[]u8`, and `==` accepts both |
