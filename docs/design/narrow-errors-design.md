# Passing on a narrower error (design)

Status: partly built.

- Built: the help text, the new names outside `core:http` and `core:listener`, and the test of all pairs (`tests/test_core_error_names.py`).
- Not built: what section 4 refuses. What works today is in SPEC.md "Typed errors".

**Recommendation: build a smaller part, without a language change.** Rename the variants of `core:` that clash, keep them apart with a
test, and correct one wrong help text. Do not accept `return f()` for a narrower error, do not widen an error value silently, and do not
add a renaming `include`. The gap is smaller than the reports say: `try`, `fail` and `include` already do the conversion.

Written 2026-12-25 on e8d952d63. Counts are measured by a script; costs are estimates.

## 1. What holds today

With `error Narrow { A }`, `error Wide { include Narrow, C }` and `fn f() -> Narrow!i32`, inside a function that fails with `Wide`:

| Form | Today |
| --- | --- |
| `try f()`, `return try f()` | accepted |
| `f() catch \|why\| { fail why }` | accepted; the report that `catch` does not widen is out of date for this form |
| `return f()` | E103, "Write return try f(...): try passes on an error that the result includes" |
| `complain(why)` where the parameter is a `Wide` | E103, "Use an explicit 'as' conversion if appropriate" |
| `complain(why as Wide)` | E103, "Only numeric casts are supported" |
| `let x: Wide = why`; `return why` from a function that gives a `Wide` | E103, as for the parameter |
| `include fs.Error, include process.Error` | **accepted now**; it was refused when the build tool was written |
| `include json.Error, include parse.Error` | E310, both declare `OutOfRange` |

The help for an error value sends the reader to `as`, which is then refused. That is a defect.

## 2. Evidence

**Propagation.** The checker saw 1,161 `try` that widen to a larger enum, and 72 `fail`. None of these needs a conversion by hand.

**`return try f()`.** 153 places: 72 widen, 81 have the same type and may already drop the `try`. The new form
would save one word in 72 places and no line.

**Functions that only widen.** 13 functions are one widening `return try`. 6 are trait methods and 5 give an operation of the module its name.
**2 exist only to widen an error value:**

```text
// table_store/main.crk: 1 line saved, if an error value widened at a parameter
fn read_change(line: []u8) -> Failure!options.Change { return try options.from_line(line) }
let wanted = read_change(input.line(lines)) catch |why| { try complain(host, lines.count, why) fail Failure.BatchStopped }

// kv/main.crk: 1 line. No change of the language is needed: compare with fs.Error.NotFound, then fail why
fn open(folder: ref core_host.DirectoryAccess, at: ref path.Path) -> Failure!core_host.FileAccess { return try dir.open_read(folder, at) }
```

**Shared names.** `core:` has 66 public error enums. Of 2,145 pairs, **52 cannot be included in one enum**, because of 14 names (a pair may clash in two):

| Name | Pairs | Enums |
| --- | --- | --- |
| `Unavailable` | 9 | `fs` (2), `io.CopyError`, `listener`, `random`, `watch` |
| `OutOfRange` | 8 | `calendar`, `json`, `json_lines`, `parse`, `timezone` |
| `UnexpectedEof` | 7 | `io.ExactReadError` against `dns`, `http_exchange`, `listener`, `net` (3) and `udp` |
| `Truncated` | 6 | `binary`, `framing`, `http_chunked`, `http_stream` |
| `TooLarge` | 6 | `framing`, `regex`, `timezone`, `udp` |
| `Invalid`, `Empty`, `PermissionDenied`, `Cancelled`, `BodyLimit`, `HeadLimit`, `OutputTooSmall`, `Inactive`, `EmptyScratch` | 5 or fewer each | the `http` modules, `parse` against the containers, `random`, `watch`, `csv` |

`json` with `parse`, `json` with `calendar`, and `fs` with `random` are pairs that ordinary programs want.

## 3. What to build

**A. Names in `core:`.** A failure that means the same in several modules is declared once in a small module and included, as
`core:room_error` is. A failure of its own gets a name of its own: `parse.Error.NumberOutOfRange`, `calendar.Error.YearOutOfRange`,
`framing.Error.FrameTruncated`. The messages stay.

The full list. Where one module holds a name that most programs already use, it keeps it (`fs.Error.Unavailable`,
`fs.Error.PermissionDenied`, `net.Error.UnexpectedEof`, `empty_error.Error.Empty`, `task.Error.Cancelled`, `http.Error.BodyLimit`
and `http.Error.HeadLimit`), as `fs` did when `process` and `net` were renamed. An enum that includes one of these errors
has the new names as well.

| Before | Now | Message |
| --- | --- | --- |
| `binary.Error.Truncated` | `IntegerTruncated` | incomplete binary integer |
| `calendar.Error.OutOfRange` | `YearOutOfRange` | local year outside 1 through 9999 |
| `csv.Error.OutputTooSmall` | `NoRoomForField` | encoded CSV field exceeds output space |
| `csv.Error.Inactive` | `CsvReaderFinished` | CSV reader already finished or failed |
| `framing.Error.Truncated` | `FrameTruncated` | stream ended inside a frame |
| `framing.Error.EmptyScratch` | `FrameNeedsScratch` | processing a nonempty frame needs scratch space |
| `framing.Error.TooLarge` | `FrameTooLarge` | frame exceeds the size limit |
| `io.ExactReadError.UnexpectedEof` | `StreamEnded` | stream ended before the requested bytes arrived |
| `io.CopyError.EmptyScratch` | `CopyNeedsScratch` | file copy needs scratch space |
| `json.Error.OutOfRange` | `JsonNumberOutOfRange` | JSON number out of range |
| `parse.Error.OutOfRange` | `NumberOutOfRange` | value out of range |
| `parse.Error.Empty` | `EmptyInput` | empty input |
| `random.Error.PermissionDenied` | `RandomNotAllowed` | permission denied |
| `random.Error.Unavailable` | `RandomUnavailable` | host random unavailable |
| `regex.Error.TooLarge` | `RegexTooLarge` | regular expression exceeds limits |
| `timezone.Error.TooLarge` | `TooManyIntervals` | more than 1024 time zone intervals |
| `udp.Error.TooLarge` | `DatagramTooLarge` | datagram exceeds packet or destination limit |
| `watch.Error.Cancelled` | `WatchCancelled` | directory watch cancelled |
| `listener.Error.Unavailable` | `ListenerUnavailable` | this backend cannot hold a listener |
| `http.Error.Invalid` | `InvalidHead` | malformed or ambiguous HTTP/1.1 head |
| `http_chunked.Error.Invalid` | `InvalidChunk` | invalid chunk framing |
| `http_chunked.Error.BodyLimit` | `DecodedBodyLimit` | decoded body exceeds configured size |
| `http_chunked.Error.Truncated` | `BodyTruncated` | incomplete chunked body |
| `http_chunked.Error.Inactive` | `ChunkedReaderFinished` | chunked reader already failed or finished |
| `http_chunked.Error.OutputTooSmall` | `NoRoomForChunk` | insufficient space for complete chunk |
| `http_stream.Error.HeadLimit` | `HeadLimitReached` | HTTP head reached its byte limit before the terminator |
| `http_stream.Error.Truncated` | `HeadTruncated` | input ended before the HTTP head terminator |
| `http_write.Error.Invalid` | `InvalidField` | invalid or unsupported HTTP/1.1 field |

No clash became a shared module. Only `PermissionDenied` had one text in two modules, and there the two mean different things: for `fs` the
system refuses access, while `random` also reports a token without the right, as `process.Error.ProgramNotAllowed` does. The other
pairs have different texts, which one shared variant could not keep.

**B. A test** that includes each pair of public error enums of `core:` in one enum. It starts green after A and holds the rule that
SPEC.md states today for some modules only.

**C. The help text.** For an error value where a larger enum is expected: "fail, try and return try pass Narrow on as Wide. Elsewhere
its type stays: take Narrow here, or call a function that fails with Wide." The word `as` disappears from it, also where the two enums are unrelated.

Ownership, moves, cleanup, `defer` and evaluation order do not change, since no rule changes. No error code is added.

## 4. What stays refused, and why

**`return f()` with a narrower error (E103).**
The rule would be: if the union of `f` differs from the result, and the enum of the result includes the error of `f`, `return f()` means
`return try f()`. It is sound, since the statement leaves anyway and the same cleanup runs. Against it:

- It is a second spelling of `return try f()`, for one word.
- `try` marks each place where a conversion of the code runs. Without it a reader cannot see that the error changes its type.
- The help is exact. The author with 19 such errors corrected them all in one round.

**An error value that widens at a parameter, a `let` or a `return`.**
One place in 23 applications would profit. If it is ever built, it should be explicit, `why as Wide`: allowed only when `Wide` includes the type
of `why`, carrying the data along, refused in the other direction (E311). It needs the code mapping of `fail` as an operation on values in
all four backends: size M.

**`catch` with a fallback of a narrower union** stays E103, as the types differ.

**An `include` that renames or drops a clashing variant.** It would make one failure appear under two names, so `error_name` and `match` no longer agree
with the module's page. The library can avoid the clash; a program can rename its own variants.

**Widening when all parts are included.** If `X` only includes `N`, and `Y` includes `N` but not `X`, then `try` of an `X!T` is E311.
It would be sound, because each variant keeps its origin. But `include X` in `Y` is one line, costs nothing for variants that are
there already, and the help names it.

## 5. Backends, tools and compile cost

- Backends: nothing changes. Codes are numbered in the enum, so a new name changes no code. Texts of `error_name` change with the names.
- Formatters and editor server: nothing changes. The two do not judge types.
- Compile cost: a shared module for one variant adds one small file to the programs that import it. The slice must measure
  this against the budgets and prefer a new name where a budget would move.
- The test of 2,145 pairs is cheap: one program with one enum for each module and a comparison of names and origins. That is how the
  count above was made.

## 6. The case against, and the alternatives

- **Against the renames:** they change public names for clashes of which programs have reported one so far. A program that meets one can catch
  the error and fail with its own. But no program outside the tree uses the names yet, so the change is cheapest now.
- **Against leaving the language as it is:** a newcomer from Zig expects a smaller error set to fit a larger one everywhere. Here the
  larger enum has other codes, so this is a conversion, and [typed errors](typed-errors-design.md) requires that a conversion is
  written in the source.
- **`via`** (typed errors, 4.5) is for enums that do not include each other. It helps with none of these cases.

## 7. Slices

| Slice | Size | Tests |
| --- | --- | --- |
| 1. Help text for error values | S | reject tests: an argument, a `let`, a `return`; each stays E103, and the help does not name `as` |
| 2. Names, and the test of all pairs | M | the pairs; `tests/pass/*-errors.crk`; `match` in the applications; the messages unchanged; locks renewed |
| 3. SPEC.md and the module pages state the rule for all of `core:` | S | documentation examples |

Programs that must stay refused: `return f()` with a narrower error, `return try f()` where the error is not included (E311), an
`include` of two enums of a program that share a name (E310), and passing a `Wide` where a `Narrow` is expected.

Slice 2 touches `core:http` and `core:listener`, which other work is changing. It should follow that work.

## 8. Questions for the owner

Answered on 2026-12-25: as recommended.

1. Rename the clashing variants of `core:` now, while nobody else uses them? **Recommended: yes.**
2. Accept `return f()` for a narrower error? **Recommended: no.**
3. Let an error value widen, as `why as Wide`? **Recommended: no**, until more than one program needs it.
