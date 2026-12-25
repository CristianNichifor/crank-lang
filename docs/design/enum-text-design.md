# Enum variants with a text (design)

Status: parked.

- Not built: everything. The owner parked it on 2026-12-24.

It stays preferred to `match` on text. The second real program, `applications/build_tool`, gave
little evidence for either: one table of five words, from text to variant only. Take it up again
when a program needs more.

**Recommendation.** Let a variant without payload have a text, in the form that error enums have. The compiler then finds
the variant of a text and the text of a variant.

## 1. Why

```text
enum Command { List = "list", Compact = "compact", Batch = "batch" }

let command = enum_from_text(Command, word) catch fail Error.Usage
match command {
    Command.List { ... }
    Command.Compact { ... }
    Command.Batch { ... }
}
```

- The formatter compares text with a literal on 110 lines. 78 of them are one table from words to variants, grouped by
  length by hand to be fast.
- On `dev`, 37 lines in `applications/`, `core/` and `base/` compare with a literal, 18 of them in tests. The commands of `kv` are such a table.
- `core:log` and `config_check` have the other direction by hand: a function from a variant to its text.
- After the lookup, an ordinary `match` must name every variant. A new command that is not handled stops the build.

## 2. The rules

- `Variant = "text"` is allowed on a variant without payload. Variants with and without a text may be mixed.
- Two variants of one enum cannot have the same text, also when it is spelled with other escapes.
- `enum_from_text(E, text)` takes a `str` or `[]u8` and gives the variant, or fails when no variant has that text.
  It compares byte by byte: no ignored case, no Unicode normalisation.
- `enum_text(value)` gives the text as a static `str`. For a variant without one it gives `Enum.Variant`, as `error_message` does.
- Nothing else changes: layout, tags, `==` and `print` are as before. The texts are in the program only if it asks for them.

The two names are working titles.

## 3. How it is compiled

The lookup becomes a function that tests the length once and then compares the texts of that length. The other direction is the
table that `error_message` already has. Both are made before the backends.

Bars: programs without it give identical C and Wasm; the lookup takes no more instructions than the formatter's table by hand; no
budget is raised.

## 4. Alternatives

| | Why not first |
| --- | --- |
| `match` on text | Small and familiar, and better for a single comparison. It needs `_`, so the compiler cannot say that a word was forgotten, and it covers one direction only |
| A map or table in the library | No new syntax, but the texts and the enum are two lists that must agree |
| Leave it | The tables stay by hand, and a word listed twice is silently dead |

`match` on text stays possible later. The two do not exclude each other.

## 5. What decides it

The second program shows whether it needs such tables, and in which direction. If it needs mostly single comparisons, `match` on text is the
better choice.
