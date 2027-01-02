# Suggested edits in JSON diagnostics

Run `crank check FILE --json` and look for the optional `fix` object on
`issues[0]`. The command leaves the file untouched and still reports the error.
For example, a misspelled field can have the title `Replace field with count`,
with `expected` set to `coutn` and `replacement` set to `count`.

| Field | Meaning |
| --- | --- |
| `title` | Description to show before accepting the edit |
| `file` | Resolved absolute path of the entry file |
| `revision` | Lowercase SHA-256 hex digest of the original file bytes |
| `start`, `end` | Zero-based Unicode code point offsets in UTF-8 text after converting CRLF and lone CR to LF. The end is exclusive. |
| `expected` | Text in that range, empty for an insertion |
| `replacement` | Text to insert in its place |

Before applying an edit, verify the path and digest against the current file
and check that the normalized text in the range equals `expected`. Discard a
stale suggestion and check again. Use the **fix range** even when it differs
from the diagnostic range. An assignment error can point to a use of a
binding while its edit changes the declaration. Preserve the file's line
endings and run the check again after accepting the edit.

Crank offers one edit when the editor finds a unique repair for a single
entry-file error and rechecks the edited program successfully with the same
source dependencies. A clean check cannot establish that the edit matches
your intent. Review changes to mutation, ownership and error propagation.

Eligible editor actions cover specific cases of E101, E103, E107, E110, E111,
E151, E160, E170, E228, E295, E360 and E714. These include [qualified calls
and reference field borrows](editor-projects.md#choose-a-quick-fix).

For a missing storage mode (E111), a call such as `buffer.push(items, 7)`
can have an insertion with `expected` set to the empty string and
`replacement` set to `"mut "`. A read-only binding or a conflicting loan
prevents the edit. The ordinary hint describes the required mode.

For an unknown name (E101), the edit replaces the name with the spelling in
the hint, such as `totl` with `total`. Crank offers it only when the two
differ by one inserted, deleted, changed or swapped character and no other
name in the file is equally close. The check still requires a clean result
after the replacement. A hint without an edit remains a suggestion to review.
Multiple errors, ambiguous repairs, changes
across files and plain text hints have no edit. Target-specific sources and
checks with explicit targets, collection overrides, unlocked imports, strict
unsafe policy, item documentation, generic explanations or budgets are
excluded. Clients can always display the ordinary diagnostic when `fix` is absent.
