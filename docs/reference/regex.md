# Byte regular expressions (`core:regex`)

Compile a byte pattern once and use it to test multiple byte slices. Patterns
are case-sensitive. Compilation copies the pattern into a bounded value, so the
input can be released or modified immediately afterwards. Matching needs no
allocator, host capability or mutable pattern.

| Call | Result |
| --- | --- |
| `regex.escape_literal(input, mut out)` | `regex.Error!usize` giving the written byte count |
| `regex.compile(raw: []u8)` | `regex.Error!regex.Pattern` |
| `regex.is_match(ref pattern, input)` | whether any contiguous substring matches |
| `regex.find(ref pattern, input)` | `option.Option(regex.Match)` with half-open byte offsets |
| `regex.cursor()` | a fresh `regex.Cursor` at byte zero |
| `regex.next_match(ref pattern, input, mut position)` | the next non-overlapping `option.Option(regex.Match)` |
| `regex.split(ref pattern, input)` | a reusable `regex.Split` yielding read-only `[]u8` fields |
| `regex.split_limit(ref pattern, input, limit)` | a reusable `regex.LimitedSplit` yielding at most `limit` fields |
| `regex.replace_all(ref pattern, input, replacement, mut out)` | `regex.Error!usize` giving the written byte count |
| `regex.replace_limit(ref pattern, input, replacement, mut scratch, mut out)` | `regex.Error!usize` after at most `scratch.len` substitutions |
| `regex.full_match(ref pattern, input)` | whether the entire input matches |

`find` chooses the smallest start offset, then the longest match beginning
there. For example, `a|aa` on `xaa` returns the range `1..3`. Use
`input[hit.start..hit.end]` to borrow the selected bytes. An empty match has
equal offsets.

For repeated searches, pass the same pattern and complete input to
`next_match` each time. The cursor holds fixed-size search state with no
borrows. Offsets and anchors always refer to the original input. The next search
starts at the previous end, advancing one extra byte after an empty match.
A match may end at the final byte boundary and be followed by one empty
match there. After that empty match or a failed search the cursor always
returns `None`.

A substring can be empty, including at the end of the input. The empty pattern
matches every input in `is_match` and only an empty input in `full_match`.

```crk test
import "core:regex"
import "core:option"

test "count digit runs" {
    let digits = try regex.compile("[0-9]+")
    mut position = regex.cursor()
    mut count = 0
    while true {
        match regex.next_match(ref digits, "one2three45", mut position) {
            option.Option.Some(_) { count += 1 }
            option.Option.None { break }
        }
    }
    assert_equal(count, 2)
}

test "validate an identifier" {
    let identifier = try regex.compile("[A-Za-z_][A-Za-z0-9_]*")
    assert(regex.full_match(ref identifier, "value_42"))
    assert(!regex.full_match(ref identifier, "42value"))
    assert(regex.is_match(ref identifier, "42value"))
}
```

## Matching literal bytes

Use `escape_literal` to treat arbitrary bytes as a literal pattern. It
prefixes each byte in `\.*+?[]^$()|{}-` with a backslash and copies all
others unchanged, including NUL, line feed and non-UTF-8 bytes. Compile
only the written prefix. There is no terminator and unused bytes are
untouched.

```crk test
import "core:regex"

test "literal alternatives" {
    mut out = [128]u8 { repeat 0 }
    let count = try regex.escape_literal("a|b", mut out)
    let pattern = try regex.compile(out[0..count])
    assert(regex.full_match(ref pattern, "a|b"))
    assert(!regex.is_match(ref pattern, "a"))
}
```

Each input byte contributes one atom. The function checks the 64-byte
input limit (`RegexTooLarge`) before output capacity (`NoRoom`). Either error
leaves the entire output unchanged. A 128-byte buffer suffices for every
accepted input. Empty input writes zero bytes and yields the empty pattern.

## Splitting into borrowed fields

Bind the result of `split` to a name before using it in a loop. The split
value holds a copy of the bounded pattern and borrows the input. Each loop
starts a fresh search on the entire input, so anchors keep their original
meaning. Fields are byte views and require no allocation.

```crk test
import "core:regex"

test "preserve trailing fields" {
    let separator = try regex.compile(",|,,")
    let fields = regex.split(ref separator, "red,,blue,")
    let lengths = [3]usize { 3, 4, 0 }
    mut index: usize = 0
    for field in fields {
        assert_equal(field.len, lengths[index])
        index += 1
    }
    assert_equal(index, 3)
}
```

With `n` non-overlapping matches, the loop yields `n + 1` fields. The
leftmost-longest rule makes the two consecutive commas in the example
one separator. Leading, adjacent and trailing matches produce empty fields.
If no separator matches, the only field is the entire input, even when empty.

Empty matches consume no bytes. Splitting `ab` with the empty pattern yields
`""`, `"a"`, `"b"`, `""`. Splitting an empty input with the same pattern yields
two empty fields. Traversing the fields has the same search cost as walking
a match cursor to exhaustion.

### Limiting the number of fields

Use `split_limit` to separate a key from a value that can itself contain
separators. The `usize` limit counts fields, including empty ones. The final
field keeps the remaining input without searching it for more separators.
A limit of zero yields no fields. A limit of one yields the complete input,
even when empty. Each loop starts with the original limit.

```crk test
import "core:regex"

test "keep the rest of the value" {
    let separator = try regex.compile("=")
    let fields = regex.split_limit(ref separator, "query=x=y", 2)
    mut count = 0
    for field in fields {
        if count == 0 { assert(field == view("query")) }
        else { assert(field == view("x=y")) }
        count += 1
    }
    assert_equal(count, 2)
}
```

The same cursor rules apply to empty matches. Splitting `ab` with the empty
pattern and a limit of two yields `""` and `"ab"`. The first separator
advances the search without consuming the `a`.

## Replacing matches with literal bytes

`replace_all` replaces each non-overlapping match in cursor order. Replacement
bytes are copied verbatim, including dollar signs, backslashes and NUL.
The matcher searches only the original input. Pass an empty replacement to
delete matches. With no matches the function copies the input unchanged.

Empty matches insert bytes, including at the final boundary. For example,
replacing `a*` in `baa` with `-` gives `-b--`. The first empty match leaves
the `b` in the output, the next match consumes both `a` bytes and the last
empty match adds one more hyphen.

```crk test
import "core:regex"

test "redact digit runs" {
    let digits = try regex.compile("[0-9]+")
    mut out = [8]u8 { repeat 0 }
    let count = try regex.replace_all(ref digits, "a12b345", "#", mut out)
    assert_equal(count, 4)
    let expected = view("a#b#")
    for i in 0..count { assert_equal(out[i], expected[i]) }
}
```

Use a separate output buffer. A sizing pass checks capacity before writing.
`NoRoom` leaves the entire output unchanged. Success returns the written
prefix length, adds no terminator and leaves the unused suffix untouched.
The function uses fixed working storage. It makes at most two cursor passes
and spends additional time linear in the output length.

### Limiting substitutions

To normalize the first two separators of a log entry while preserving its
message, lend two match slots. The slot count limits substitutions, including
zero-width matches. With zero slots the function copies the input unchanged.

```crk test
import "core:regex"

test "log columns" {
    let spaces = try regex.compile(" +")
    mut spans = [2]regex.Match { repeat regex.Match { start: 0, end: 0 } }
    mut out = [32]u8 { repeat 0 }
    let n = try regex.replace_limit(ref spaces, "12:04  INFO   two  spaces", "\t", mut spans, mut out)
    assert(out[0..n] == view("12:04\tINFO\ttwo  spaces"))
}
```

The function searches the original input once with a cursor. It stops
requesting matches when scratch fills. A single search can still inspect
the entire suffix. After checking output capacity, the function copies
the gaps, literal replacements and remaining suffix using the recorded
offsets. The same output guarantees as `replace_all` apply on success and
on `NoRoom`. Scratch contents are unspecified on either outcome. Reuse
the slots without clearing them. Neither operation allocates.

## Syntax

Patterns are sequences of atoms, each optionally followed by one quantifier.

| Syntax | Meaning |
| --- | --- |
| `a` | literal byte `a` |
| `.` | any byte except line feed (10) |
| `[abc]` | any listed byte |
| `[a-z]` | inclusive unsigned byte range |
| `[^a-z]` | any byte outside the class |
| `a?` | zero or one occurrence |
| `a*` | zero or more occurrences |
| `a+` | one or more occurrences |
| `a&#124;b` | either alternative |
| `^` at the start of an alternative | require the beginning of the input |
| `$` at the end of an alternative | require the end of the input, including after any final line feed |

An unescaped `|` outside a class separates alternatives. For example, `^cat|dog$`
matches input starting with `cat` or ending with `dog`. Every alternative must
contain at least one atom when a separator is present. The limit of 64 atoms
applies to the entire pattern. The matcher tries each alternative independently.

Classes can combine ranges and literal bytes. Escape `-` and `]` to include
them in a class. A leading unescaped `^` in a class negates it, and other
positions treat `^` as a literal. Class membership and negation cover all 256
byte values. The unescaped `.` in a class is a literal period.

A backslash followed by one of `\.*+?[]^$()|{}-` denotes that literal byte.
The escapes `\n`, `\r` and `\t` denote line feed, carriage return and tab.
These are pattern escapes. In a Crank string literal the backslash itself must
also be escaped. Raw pattern bytes can contain any byte, including NUL and
non-UTF-8 data.

## Limits and errors

- `RegexTooLarge` rejects patterns above 1024 raw bytes or 64 consuming atoms.
- `Malformed` rejects an unescaped quantifier without an atom, a second
  quantifier, a misplaced anchor, an unmatched or empty class, a descending
  range, an unescaped hyphen outside a range within a class, and a trailing
  backslash.
- `Unsupported` rejects grouping, counted repetition, nested
  classes and unknown escapes (including shorthand classes and backreferences).

Capturing groups, replacement templates, Unicode character classes and flags are
outside the current API. No syntax for these features is accepted implicitly.

The matcher maintains one reachability state per atom boundary. Each input
byte visits at most 64 atoms, keeping competing matches in the same state set.
For `is_match` and `full_match`, an anchored alternative stops as soon as
all its states become unreachable. Boolean queries use 65 boundary states.
Offset queries advance all eligible alternatives together. Each atom stores
the earliest start that can consume the next byte there, or marks that state
unreachable. Once a match is found, the search stops when every remaining
path starts later. For example, finding `z+|a|aa` in a run of `a` bytes only
needs the first two bytes.

For `m` atoms and `n` input bytes, one search takes O((m + 1)(n + 1)) time.
The compiled pattern and cursor each store a 64-bit mask of alternatives.
When a cursor search reaches the final boundary, subsequent searches skip
alternatives that never matched anywhere in that suffix. For example,
`a|a*b` rules out `a*b` in the first search of a run of `a` bytes.
An alternative that can match later may still need repeated scans.
For example, `a|a*b?$` can match an empty suffix after a run of `a` bytes
followed by `c`. Iterating over every match can still take
O((m + 1)(n + 1)²) time with fixed storage.
Compilation takes linear time in the raw pattern length. Byte-range expansion
is bounded by the 256-byte alphabet.
Neither operation allocates or recurses. The compiled pattern's size is bounded
by the fixed 64-atom representation.

Cases: `tests/pass/regex.crk`.
