# Syntax ergonomics: less to write, nothing hidden

Status: built.

- Built: proposals 1 to 9 (SPEC.md "Grammar outline", "Range loops", "String bytes" and "Tests";
  `tests/test_short_forms.py`). `crank fix` rewrites old spellings.
- Built: proposal 10, formatted output in one call, `format.write` with plain `{}`
  ([reference](../reference/format-write.md)).

Written 2026-12-12 on base d5c81620, approved by the owner the same day. "Today" in the text is that
commit.

## Summary

Crank's syntax is in good shape. On the same small task it needs fewer tokens
than Rust and Zig and more than Go and Python (section 3). Nothing needs a redesign.
What slows a reader or writer is a short list of small gaps:

- characters are written as numbers (`byte == 45`), and text as number arrays;
- an array of 256 zeros is written as 256 zeros;
- every failure is written `return fail(X())`, and turning one error into
  another takes ten tokens around the one that matters;
- a counting loop needs three separate lines that must agree;
- an enum value without a payload has `()` when built and none when matched;
- tests cannot use `try`.

Nine small changes fix these, and every one reuses a form or an idea that Crank or a
well-known language already has. Together they remove about **4.7% of
tokens and 3.2% of lines** over the tree, **7%** of the log summariser's tokens and 15% of
the sample program in section 6. The saving is modest; the main gain is that the
remaining code says what it means.

A throwaway prototype of proposals 1-9 passed the sample program's test on all four
backends. Except for range loops that contain `continue`
(proposal 4), the Direct Wasm modules were byte-identical to today's.

| # | Change | Sites in tree | Saves (tokens / lines) | Effort | Recommendation |
| --- | --- | ---: | ---: | --- | --- |
| 1 | `fail X` as a statement; `catch fail X`, `catch return x` | 423 + 12 | 1,329 / 0 | S | **do now** |
| 2 | Byte literals: `'0'`, `'\n'` | 172 or more | 0 (clarity) | S | **do now** |
| 3 | `Level.Info` without `()` | 235 | 470 / 0 | S | **do now** |
| 4 | `for i in 0..n` | 155 | 1,085 / 310 | M | **do now** |
| 5 | A string literal works where `[]u8` is expected | 139 | 2,712 / 0 | S-M | **do now** |
| 6 | `try` inside tests | 15 tests or more | not counted | S | **do now** |
| 7 | A `!void` function may simply end | 269 | 269 / 247 | S | **do now** |
| 8 | `Entry { level, millis }` | 100 | 200 / 0 | S | **do now** |
| 9 | `[256]usize { repeat 0 }` | 22 | 1,808 / 17 | S-M | **do now** |
| 10 | `format.write(mut out, "line {}: {}\n", a, b)` (already designed) | 24 calls in the log summariser | not counted | M | built |

Effort is an estimate. Counts are measured as described in section 1.

**Two gains that need no new syntax.** 515 of 815 written type arguments are
already optional: `map.len(i32, m)` can be `map.len(m)` today. A
`crank fix` rule would remove 1,631 tokens, as much as a good syntax change. And
11 of the log summariser's error handlers exist only because `core` still
fails with strings. That is the planned typed-error migration, not a syntax
problem (section 4).

### Decisions for the owner

| # | Question | Recommended answer |
| --- | --- | --- |
| Q1 | May a `!void` function end without `return`? Success becomes implicit; failure stays visible. | Yes. A function without an error already ends this way. |
| Q2 | Is a range loop worth new syntax? [docs/status/parity-audit.md](../status/parity-audit.md) G7 chose `range.half_open(0, n)` with "no new syntax". | Yes, reverse G7: `a..b` already means this in slices. |
| Q3 | Keep `return fail(X)` beside `fail X`? | Only during migration. Now rejected (E002). |
| Q4 | Do we want `if` and `match` as values? [docs/status/language-gaps.md](../status/language-gaps.md) 4.1 rule 5 says no. | Keep no. About 40 sites in the tree would change (section 4). |
| Q5 | Should the first `format.write` have the `{:>8.2}` mini-language? | No. Ship `{}` first; keep `padded_*` calls for columns. |

## 1. What was measured

**Corpus:** `core`, `base`, `examples`, `applications`, `benchmarks`,
`selfhost` and `tests/pass`, without duplicates, invalid examples and the
edit-reuse workload: 319 files, 17,860 code lines, 166,290 tokens, counted over
the parser's tokens and syntax tree. The log summariser (`applications/log_summary` on
`feat/log-summary`, 4649b996; 463 lines, 4,177 tokens) is counted separately.

| Construct | Tree | Log summariser | What it tells us |
| --- | ---: | ---: | --- |
| `mut` on a call argument | 1,677 | 62 | Frequent, but says who may write. Keep |
| Type arguments written / of these, already optional | 815 / 515 | 6 / 2 | Tool problem. Tested in the tree by removing them and re-checking each file; the log summariser's 2 is an estimate |
| `let x: u64 = 0` and similar | 549 | 7 | The type is information. Range loops remove up to 155 of them |
| `return fail(...)` | 423 | 19 | Two words and parentheses for one idea |
| `as` on a value / on a literal | 468 / 128 | 2 / 2 | Deliberate: no hidden conversion |
| Array literals `[N]T { }` | 333 | 0 | 111 of them are text spelled as numbers |
| Match arms with the enum name | 307 | 10 | Repeats the type of the matched value |
| `return` as last line of a `!void` function | 269 of 343 functions | 6 of 8 | No information |
| Import lines / with `as` | 241 / 32 | 19 / 4 | Often needed because a local may not share a module's name (E293) |
| `Variant()` without a payload | 235 | 22 | `()` carries nothing |
| `while i < n` loops ending in `i += 1` | 171 of 384 | 2 of 11 | 155 match a range loop exactly |
| Field written `name: name` | 100 of 880 | 11 of 41 | Says the name twice |
| Arrays of three or more equal values | 22 | 0 | 1,830 tokens, 83 per site |
| `move` on a return | 61 | 2 | Visible ownership. Keep |
| `view("...")` | 28 | 32 | Rare in old code, common in new code |
| `if`/`else` only choosing a value | 7 | 0 | A value form would be rarely used |

**Limits.** Savings are calculated per site, not by rewriting the tree. Numeric
tables in `core` inflate the token total, so percentages are slightly low.
The 172 byte sites count only `u8` literals in comparisons and arithmetic.
Part of proposal 5 is available today by writing `view("...")` instead of a number array.

**Prototype.** It patched the parser and checker in memory, outside the tree.

| Check | Result |
| --- | --- |
| All 1,062 `.crk` files parsed by both parsers | 1,059 identical trees. One reject fixture becomes valid by design (`catch-binding-bare-return`, E314); two gain only the implied final `return` |
| Sample program | Its test passes on the interpreter, native, Clang Wasm and Direct Wasm. Output compared on the interpreter and native: the same |
| Executed Wasm instructions, proposals 1-3, 5 and 7-9 (sample program with its old loop, and a small second program) | same: 4,160 and 3,542 (Clang), 8,109 and 786 (Direct). Direct modules byte-identical |
| `repeat` in the sort benchmark, 1,000 numbers | same: 590,414 (Clang), 913,174 (Direct). Direct modules byte-identical |
| Range loop without `continue`, summing 1,000 elements | same: 16,604 (Clang), 39,231 (Direct). Direct modules byte-identical |
| Range loop with `continue`, sample program | Clang same (3,909); Direct 8,109 to 8,449, **+4.2%** (see proposal 4) |

## 2. The proposals

Unless a proposal says otherwise: old code keeps working; the change becomes an existing
tree form in the parser or checker, so no backend changes; the LSP needs
nothing beyond the shared parser. `crank fmt` never changes tokens, so
migration belongs to a `crank fix` rule ([docs/design/tooling-design.md](tooling-design.md)).
"Today" lines are quoted from real code, shortened where marked `...`.

### 1. `fail X`, and leaving directly after `catch`

```text
// today, core/io.crk:40
write_stdout(data) catch |_e| { return fail(Error.OutputFailed()) }
// proposed (with 3)
write_stdout(data) catch fail Error.OutputFailed
```

`fail` leaves the function, as `throw` does in Swift and `raise` in Python. The
error stays visible where it happens, with the noise around it gone.

- **Grammar:** `statement += "fail" expression`;
  `catch-handler += "fail" expression | "return" [expression] | "break" [label] | "continue" [label]`,
  with or without `|e|`. Reserve `fail`; nothing in the tree declares that name.
- **Ambiguity:** none found. `fail("x")` alone on a line is E151 today, so no valid program changes meaning.
- **Unchanged:** a handler must still be the first thing its statement evaluates (E314).
- **May be misread:** `catch fail X` as "catch a fail". The `let` before it helps.
- **Messages:** E314's "needs a block" goes away for these words. Today
  `catch return 3` says "Unknown name 'return'".
- **Fix tool:** yes for `return fail(X)`, and for handlers whose binding is unused.

### 2. Byte literals

```text
// today, examples/expression-evaluator.crk
if data[pos] < 48 or data[pos] > 57 { return fail("error") }
// proposed (with 1)
if data[pos] < '0' or data[pos] > '9' { fail Error.Digit }
```

This is the clearest reading gain. The Go and Zig ports of the same benchmarks write
`'0'`; ours needs an ASCII table. The log summariser had to declare
constants for six bytes.

- **Grammar:** a new number token: `'`, one printable ASCII character or
  `\n \r \t \0 \\ \'`, `'`. It is the same value as the number and takes its type from context,
  or `u8` when there is none. It also works in match ranges: `'a'..='z' { }`.
- **Ambiguity:** none; `'` is an invalid character today.
- **May be misread:** as a Unicode character. Reject `'é'` and suggest a string.
  A future character type must be decided with this (docs/design/text-format-design.md already writes `' '` as a fill byte).
- **Fix tool:** no; it cannot know whether 48 means `'0'`. The lexer, formatter and editor grammar need the token.

### 3. Payload-free variants without `()`

```text
// today                                   // proposed
return fail(entry.Error.BadTime())         fail entry.Error.BadTime
```

Patterns are already written without `()`. The log summariser's author calls
this "the first mistake everyone makes"; today it gives E130 about "Type values".

- **Grammar:** unchanged. The checker turns `Enum.Variant` into the constructor.
- **Ambiguity:** none: an enum has no other members. A variant that needs a payload says so.
- **Fix tool:** yes, at all 235 sites.

### 4. Counting loops

```text
// today, core/format.crk                  // proposed
mut index: usize = 0                       for index in 0..count { out[index] = value }
while index < count {
    out[index] = value
    index += 1
}
```

The range excludes its end, like a slice `a..b`. The index cannot be
changed in the body, so `continue` can no longer skip the increment. 155 of the 171 counter
loops convert exactly.

- **Grammar:** `"for" ["mut"] identifier "in" expression [".." expression] block`.
  No lookahead: today the parser stops with "Expected '{', found '..'". `for mut i in a..b` is an error.
- **Meaning:** both ends are evaluated once. If `a >= b`, the body never runs. Literals take
  the other end's type; two literals give `usize`.
- **May be misread:** whether the end is included. Match ranges use `..=` for that, so the two stay distinct.
- **Cost:** lower it to exactly today's `while` and the proof that removes
  bounds checks still applies. A body with `continue` must advance the index
  first, and that loses the proof (+4.2% above). `crank_lang/ir/bounds_facts.py` must learn this form **before** it ships.
  No loop in the converted 155 has a `continue`.
- **Fix tool:** yes, where the bound is not written and the index is not used afterwards.

### 5. String literals as bytes

```text
// today, applications/log_summary/entry.crk
if level == view("INFO") or level == view("WARN") or level == view("DEBUG") { return false }
// proposed
if level == "INFO" or level == "WARN" or level == "DEBUG" { return false }

// today, examples/compiler-workload/main.crk
try append(mut data, [9]u8 {108, 101, 116, 32, 120, 32, 61, 32, 49})
// proposed
try append(mut data, "let x = 1")
```

Number literals already take their type from context; this gives string literals the
same rule. It applies to a **literal only**, where `[]u8` is expected: an argument, a comparison,
a return or an annotated `let`. A `str` variable still needs `view(s)`, so no conversion is hidden.

- **Grammar:** unchanged. The checker treats the literal as `view("...")`. Nothing is copied.
- **Generics:** like a number, the literal decides no type parameter.
- **Also needed:** `let line: []u8 = "..."` must stop giving E171; a literal lives for the whole program.
- **May be misread:** that `str` and `[]u8` are the same type. E103 should say "write view(name)".
- **Fix tool:** yes for `view("...")`. The 111 number arrays can only be suggested.

### 6. `try` in tests

```text
// today, applications/log_summary/main.crk
fn total_of_two() -> Error!void { ... return }
test "entries add up" { total_of_two() catch assert(false) }
// proposed
test "entries add up" { mut summary = try new_summary() ... }
```

Today a fallible test needs a helper function, and the failure loses its error and line.
A failed `try` should fail the test and print the error's name and line.

- **Grammar:** unchanged. The checker allows `try` of any error type in a test.
- **Cost:** only the test runner changes. Cleanup runs as on any error return. `traps` tests still need a trap: an error fails them.
- **Fix tool:** no. Inlining a helper is a person's choice.

### 7. The end of an `E!void` function is success

```text
// today, core/format.crk                  // proposed
    w.used += 1                                w.used += 1
    return                                 }
}
```

A plain `fn f() { }` already ends without `return`. Functions that return a value still must return one (E105).

- **Grammar:** unchanged. The checker adds the `return`.
- **May be misread:** an unfinished function now compiles, as in a plain function today. This is the one
  change that makes something implicit, hence Q1.
- **Fix tool:** yes, at all 269 sites. An early `return` stays.

### 8. Field shorthand

```text
// today, core/bytes.crk:26
return Statistics { bytes: data.len, lines: lines, digits: digits, checksum: checksum }
// proposed
return Statistics { bytes: data.len, lines, digits, checksum }
```

Crank already reads fields this way: `let Point { x, y } = p`. Rust and JavaScript build them this way too.

- **Grammar:** `field-value = identifier [":" expression]` inside a record or named-field variant.
- **Ambiguity:** none; today it is E002 "Expected ':'".
- **Ownership:** an owning field still needs `key: move key`. The move stays visible (59 sites).
- **Fix tool:** yes. LSP rename must expand `lines` to `lines: new_name`; this is the only extra editor work.

### 9. Arrays of one repeated value

```text
// today, benchmarks/programs/sort/main.crk: 256 zeros over 16 lines
mut counts = [256]usize { 0, 0, 0, 0, ... }
// proposed
mut counts = [256]usize { repeat 0 }
```

Those zeros are 512 of the sort program's 1,121 tokens. `core/format.crk` writes out
20 of them three times. Rust writes `[0; 256]` and Zig `@splat(0)`; a word says it better.

- **Grammar:** inside an array literal only, `"{" "repeat" expression "}"`.
- **Ambiguity:** `repeat` right after the brace must always be this word, because `{ repeat -1 }` could also be a
  subtraction. A variable of that name needs parentheses there; functions named `repeat` are unaffected.
- **Meaning:** the value is evaluated once and must be copyable.
- **May be misread:** as a loop. The message for a wrong element count (E103) should suggest it.
- **Cost:** expanding it in the parser gives today's code. A length from `comptime N` needs a new tree node in each
  backend, so ship literal and constant lengths first.
- **Fix tool:** yes, for equal literals.

### 10. Formatted output in one call (built)

```text
// today, applications/log_summary/main.crk
try format.text(mut out, "malformed lines: ")
try format.decimal_u64(mut out, count)
try format.byte(mut out, NEWLINE)
// proposed
try format.write(mut out, "malformed lines: {}\n", count)
```

This is slice F6 of [docs/design/text-format-design.md](text-format-design.md) 4.6, not a new idea. It becomes the
same calls at compile time, with one `try` and no general variadics. The log summariser has 24 such calls, 345 tokens, 8% of the program.

The design's `{:>8}` and `{:.2}` specs are exactly the signs the owner wants to
avoid. Start with `{}`, `{{` and `}}`; keep `padded_u64` for columns, where words are clearer.
Wrong argument counts are compile errors (E341). No migration tool.

## 3. Compared with other languages

Tokens / code lines, all counted by one simple tokenizer, comments excluded.
It splits tokens slightly differently from Crank's own.

| Program | Crank | Go | Rust | Zig | Python | Swift |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Level report (section 6) | 595 / 80 | 437 / 84 | 613 / 84 | 717 / 60 | 256 / 37 | 310 / 43 |
| same, proposals 1-9 | **508 / 68** | | | | | |
| group-by | 529 / 58 | 426 / 67 | 642 / 72 | 739 / 63 | | |
| json | 1,574 / 189 | 1,222 / 212 | 1,304 / 187 | 1,486 / 170 | | |
| sort | 1,121 / 104 | 537 / 85 | 642 / 68 | 872 / 81 | | |
| binary-trees | 613 / 73 | 544 / 74 | 625 / 69 | 852 / 74 | | |

**Sources.** The level report was written for this document; Go 1.27.4, rustc 1.99.0,
Zig 0.17.1 and Python 3.14.0 ran it with the same output. Crank, Rust and
Zig include a test; Python's was not run. Swift is not installed here: its program was
**not compiled**, and Swift statements are general knowledge. The other four programs are this
repository's benchmark ports, written for speed, not style. All
four sort programs use the same algorithm; Crank's row is high because of 256 written zeros (proposal 9). The log summariser (463 lines) has only a C port and a
Python test oracle, so it is used for construct counts instead.

What follows is judgement:

| Language | Does better | Signs to avoid | Where a newcomer stops |
| --- | --- | --- | --- |
| Go | `'0'`, short loops, `Printf` | `:=` beside `=`, `<-` | `if err != nil` repeated after each call |
| Rust | shorthand, `'0'`, ranges, `?` in tests | `&'a`, `::<>`, `\|_\|`, `#[...]`, a lone `?` | lifetimes, `Ok(())`, `map_err(\|_\| ...)` |
| Zig | `catch return`, `!void` may just end, `try` in tests | `.{}`, `.?`, `.*`, `@intFromEnum`, `+%` | `.{ .level = level }`, `{s}` against `{d}` |
| Swift | `throw X`, string cases | `$0`, `!`, `??`, leading `.case` | `inout` with `&`, argument labels |
| Python | least to write | `**`, `[::-1]`, `__name__` | hidden exceptions, no visible cost |
| Crank | `and`/`or`, `mut` and `move` at calls, `catch` | few; `\|e\|` is the main one | `48`, `Level.Info()`, `catch \|_e\| { return fail(...) }`, `with IO = stdio(host)` |

## 4. Asked for, but not a syntax change now

- **`if` and `match` as values: no.** In the tree, 33 places set a default and then an `if` replaces it, and 7 choose
  between two values with `if`/`else`. The log summariser has none of either, although its author missed the form. It would turn some
  `mut` into `let`, but save almost no tokens, need a "value of a block" rule, and complicate cleanup and `catch` placement. If
  it returns, take only `let x = if c { a } else { b }`, with one expression per branch.
- **Match arms without the enum name: later.** `Ignored {}` instead of `Line.Ignored {}` would save 692 tokens at 307 arms and
  ran in the prototype. But it makes two spellings, since a nested pattern must stay long: in `Unary(Neg)`, `Neg` would look
  like a binding. The long form also tells a reader the matched type. Judge it again after 1-9.
- **Views inside error unions and `Option`: yes, but as ownership work.** The log summariser returns offsets and
  cuts the line again in the caller, because `E!Entry` with a `[]u8` field is E713.
  This hurts readers more than any spelling in this document. The syntax already exists; the missing part is origin tracking
  (E3 in docs/status/language-gaps.md 3.1, [docs/reference/stored-views.md](../reference/stored-views.md)). Give it its own task.
- **String errors: removed.** `!T` and `fail "text"` are gone from the language. Every fallible function names its error enum
  ([docs/design/typed-errors-design.md](typed-errors-design.md), section 10).
- **Being fixed elsewhere, not designed here:** E317 in module tests, false E808 warnings, `while true` not counting as
  never-ending, and unclear messages (including E130 for `Level.Info`).

## 5. Rejected, and what must stay

| Idea | Why not |
| --- | --- |
| `value.method()` | Decided: calls are qualified |
| `?` for `try`, `?T` for `Option(T)`, `??` | Words are preferred to signs |
| `=>` arms, `:=`, `.Variant`, `i++` | A second spelling, or a new sign, for something already short |
| Dropping `mut` at calls | 1,677 sites, all informative: they show who may write |
| Dropping `move` on return | Only 61 sites, and ownership would have an exception |
| Inferring `mut n = 0` from later use | The type would be decided far from the line |
| Implicit numeric conversion | Hides loss and traps |
| `[1, 2, 3]` without a type | Needs lookahead to tell `[5]` from `[5]T {`; proposals 5 and 9 remove much of the need |
| Default field values | A forgotten field would compile; only 104 zero fields in the tree |
| `comptime T: Ordered` instead of `where T: Ordered` | Only 48 sites, and `comptime N: usize` already means "a value of this type" |
| `catch { ... }` without `\|e\|` | Proposal 1 covers the common case |
| Optional braces, significant indentation | No gain, and harder to recover from errors |
| General string interpolation | Hides formatting cost and failure; `format.write` shows both |
| Guards in `match`, tuples | Decided in docs/status/language-gaps.md 4.1 and 4.3 |
| A local with the same name as a module | Would remove most `import ... as`, but `text.len` would have two meanings |

One small gap is worth closing but is not ranked: `_` in numbers is already designed (docs/design/numerics-design.md C4).

**Already good; do not change:** `and` and `or`; `try` in front of the call; `E!T`; `let` and `mut`; `match` that must cover
every case; `_` as the only catch-all; `defer`; qualified names; one formatter without options; no semicolons; `test "name"`; `traps division_by_zero`.

## 6. One program, today and proposed

It reads `LEVEL milliseconds` lines and prints the count and mean per level. The
first version compiles, is formatted, and passes its test on four backends at d5c81620. The second
ran on the prototype with the same output. It uses proposals 1-9.

### Today (80 code lines, 595 tokens)

```text
import "core:io"
import "core:parse"

// Reads "LEVEL milliseconds" lines and prints the count and mean per level.

error LineError {
    include parse.Error,
    BadLevel = "unknown level",
    NoDuration = "duration is missing",
}

enum Level { Info, Warn, Error }

type Entry { level: Level, millis: u32 }
type Total { count: u64, millis: u64 }

fn level_of(word: []u8) -> LineError!Level {
    if word == view("INFO") { return Level.Info() }
    if word == view("WARN") { return Level.Warn() }
    if word == view("ERROR") { return Level.Error() }
    return fail(LineError.BadLevel())
}

fn parse_line(line: []u8) -> LineError!Entry {
    mut end: usize = 0
    while end < line.len and line[end] != 32 { end += 1 }
    let level = try level_of(line[0..end])
    if end == line.len { return fail(LineError.NoDuration()) }
    let millis = try parse.value(u32, line[end + 1..line.len])
    return Entry { level: level, millis: millis }
}

fn slot(level: Level) -> usize {
    match level {
        Level.Info { return 0 }
        Level.Warn { return 1 }
        Level.Error { return 2 }
    }
}

fn add_line(totals: mut []Total, line: []u8) -> LineError!void {
    let entry = try parse_line(line)
    let at = slot(entry.level)
    totals[at].count += 1
    totals[at].millis += entry.millis as u64
    return
}

fn summarise(totals: mut []Total, text: []u8) {
    mut start: usize = 0
    mut at: usize = 0
    while at < text.len {
        let end = at
        at += 1
        if text[end] != 10 { continue }
        let line = text[start..end]
        start = at
        add_line(mut totals, line) catch |why| {
            print("skipped:", error_message(why))
            continue
        }
    }
}

fn report(name: str, total: Total) {
    if total.count == 0 { return }
    print(name, total.count, "mean", total.millis / total.count)
}

fn main(host: Host) -> io.Error!i32 {
    mut totals = [3]Total {
        Total { count: 0, millis: 0 },
        Total { count: 0, millis: 0 },
        Total { count: 0, millis: 0 },
    }
    with IO = stdio(host) {
        mut heap = system_allocator()
        let text = try io.read_all(mut heap)
        summarise(mut totals, text)
    }
    report("INFO", totals[0])
    report("WARN", totals[1])
    report("ERROR", totals[2])
    return 0
}

fn check_line() -> LineError!void {
    let entry = try parse_line(view("WARN 250"))
    assert_equal(entry.millis, 250)
    return
}

test "a good line gives its level and duration" {
    check_line() catch assert(false)
}
```

### Proposed (68 code lines, 508 tokens)

```crk test
import "core:io"
import "core:parse"

// Reads "LEVEL milliseconds" lines and prints the count and mean per level.

error LineError {
    include parse.Error,
    BadLevel = "unknown level",
    NoDuration = "duration is missing",
}

enum Level { Info, Warn, Error }

type Entry { level: Level, millis: u32 }
type Total { count: u64, millis: u64 }

fn level_of(word: []u8) -> LineError!Level {
    if word == "INFO" { return Level.Info }
    if word == "WARN" { return Level.Warn }
    if word == "ERROR" { return Level.Error }
    fail LineError.BadLevel
}

fn parse_line(line: []u8) -> LineError!Entry {
    mut end: usize = 0
    while end < line.len and line[end] != ' ' { end += 1 }
    let level = try level_of(line[0..end])
    if end == line.len { fail LineError.NoDuration }
    let millis = try parse.value(u32, line[end + 1..line.len])
    return Entry { level, millis }
}

fn slot(level: Level) -> usize {
    match level {
        Level.Info { return 0 }
        Level.Warn { return 1 }
        Level.Error { return 2 }
    }
}

fn add_line(totals: mut []Total, line: []u8) -> LineError!void {
    let entry = try parse_line(line)
    let at = slot(entry.level)
    totals[at].count += 1
    totals[at].millis += entry.millis as u64
}

fn summarise(totals: mut []Total, text: []u8) {
    mut start: usize = 0
    for at in 0..text.len {
        if text[at] != '\n' { continue }
        let line = text[start..at]
        start = at + 1
        add_line(mut totals, line) catch |why| {
            print("skipped:", error_message(why))
            continue
        }
    }
}

fn report(name: str, total: Total) {
    if total.count == 0 { return }
    print(name, total.count, "mean", total.millis / total.count)
}

fn main(host: Host) -> io.Error!i32 {
    mut totals = [3]Total { repeat Total { count: 0, millis: 0 } }
    with IO = stdio(host) {
        mut heap = system_allocator()
        let text = try io.read_all(mut heap)
        summarise(mut totals, text)
    }
    report("INFO", totals[0])
    report("WARN", totals[1])
    report("ERROR", totals[2])
    return 0
}

test "a good line gives its level and duration" {
    let entry = try parse_line("WARN 250")
    assert_equal(entry.millis, 250)
}
```

## 7. Suggested order

1. Proposals 3, 7, 8 and 9, and the type-argument fix rule: small and independent.
2. Proposals 1 and 2: parser and lexer, with the `return fail` fix rule.
3. Proposals 5 and 6: checker and test runner.
4. Proposal 4, with the bounds proof for `continue` and the instruction-count gate.
5. Proposal 10, after `core:format` has typed errors.

Each is one pull request with fixtures on four backends and a `SPEC.md` change. Run each
fix rule as its own commit, and require unchanged IR for every file it touches.
