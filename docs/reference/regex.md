# Byte regular expressions (`core:regex`)

Compile a byte pattern once and use it to test multiple byte slices. Patterns
are case-sensitive. Compilation copies the pattern into a bounded value, so the
input can be released or modified immediately afterwards. Matching needs no
allocator, host capability or mutable pattern.

| Call | Result |
| --- | --- |
| `regex.compile(raw: []u8)` | `regex.Error!regex.Pattern` |
| `regex.is_match(ref pattern, input)` | whether any contiguous substring matches |
| `regex.find(ref pattern, input)` | `option.Option(regex.Match)` with half-open byte offsets |
| `regex.full_match(ref pattern, input)` | whether the entire input matches |

`find` chooses the smallest start offset, then the longest match beginning
there. For example, `a|aa` on `xaa` returns the range `1..3`. Use
`input[hit.start..hit.end]` to borrow the selected bytes. An empty match has
equal offsets. When iterating, advance at least one byte after an empty
match and stop at the input end.

A substring can be empty, including at the end of the input. The empty pattern
matches every input in `is_match` and only an empty input in `full_match`.

```crk test
import "core:regex"

test "validate an identifier" {
    let identifier = try regex.compile("[A-Za-z_][A-Za-z0-9_]*")
    assert(regex.full_match(ref identifier, "value_42"))
    assert(!regex.full_match(ref identifier, "42value"))
    assert(regex.is_match(ref identifier, "42value"))
}
```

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

- `TooLarge` rejects patterns above 1024 raw bytes or 64 consuming atoms.
- `Malformed` rejects an unescaped quantifier without an atom, a second
  quantifier, a misplaced anchor, an unmatched or empty class, a descending
  range, an unescaped hyphen outside a range within a class, and a trailing
  backslash.
- `Unsupported` rejects grouping, counted repetition, nested
  classes and unknown escapes (including shorthand classes and backreferences).

Capturing groups, replacement, Unicode character classes and flags are
outside the current API. No syntax for these features is accepted implicitly.

The matcher maintains one reachability state per atom boundary. Each input
byte visits at most 64 atoms, keeping competing matches in the same state set.
For `is_match` and `full_match`, an anchored alternative stops as soon as
all its states become unreachable. The offset query `find` scans the full
input for each alternative to select the leftmost-longest match.
For `m` atoms and `n` input bytes, matching takes O((m + 1)(n + 1)) time and
uses a fixed array of 65 boolean states for boolean queries. The offset
query stores a live bit and the earliest start at each boundary instead.
Compilation takes linear time in the raw pattern length. Byte-range expansion
is bounded by the 256-byte alphabet.
Neither operation allocates or recurses. The compiled pattern's size is bounded
by the fixed 64-atom representation.

Cases: `tests/pass/regex.crk`.
