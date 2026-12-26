# Migrate a project between Crank snapshots

Crank identifies [development snapshots](versioning.md) by commit. Keep the
old installation and a clean copy of your project, including manifests,
locks and pinned dependencies. Record the old toolchain's `REVISION`, test
results and expected application output before changing anything.

## Updating from #290

These error variants of `core:` have new names, so that one error enum can include
any two enums of `core:`. The messages are the same.

| Before | Now |
| --- | --- |
| `process.Error.NotFound` | `process.Error.ProgramNotFound` |
| `process.Error.PermissionDenied` | `process.Error.ProgramNotAllowed` |
| `process.Error.Failed` | `process.Error.ProcessFailed` |
| `process.WaitError.TimedOut` | `process.WaitError.ProcessTimedOut` |
| `net.Error.NotGranted` | `net.Error.ConnectionNotGranted` |
| `net.Error.ReadFailed` | `net.Error.ConnectionReadFailed` |
| `net.Error.WriteFailed` | `net.Error.ConnectionWriteFailed` |
| `net.Error.CloseFailed` | `net.Error.ConnectionCloseFailed` |
| `net.Error.OpenFailed` | `net.Error.ConnectionOpenFailed` |
| `binary.Error.Truncated` | `binary.Error.IntegerTruncated` |
| `calendar.Error.OutOfRange` | `calendar.Error.YearOutOfRange` |
| `csv.Error.OutputTooSmall` | `csv.Error.NoRoomForField` |
| `csv.Error.Inactive` | `csv.Error.CsvReaderFinished` |
| `framing.Error.Truncated` | `framing.Error.FrameTruncated` |
| `framing.Error.EmptyScratch` | `framing.Error.FrameNeedsScratch` |
| `framing.Error.TooLarge` | `framing.Error.FrameTooLarge` |
| `io.ExactReadError.UnexpectedEof` | `io.ExactReadError.StreamEnded` |
| `io.CopyError.EmptyScratch` | `io.CopyError.CopyNeedsScratch` |
| `json.Error.OutOfRange` | `json.Error.JsonNumberOutOfRange` |
| `parse.Error.OutOfRange` | `parse.Error.NumberOutOfRange` |
| `parse.Error.Empty` | `parse.Error.EmptyInput` |
| `random.Error.PermissionDenied` | `random.Error.RandomNotAllowed` |
| `random.Error.Unavailable` | `random.Error.RandomUnavailable` |
| `regex.Error.TooLarge` | `regex.Error.RegexTooLarge` |
| `timezone.Error.TooLarge` | `timezone.Error.TooManyIntervals` |
| `udp.Error.TooLarge` | `udp.Error.DatagramTooLarge` |
| `watch.Error.Cancelled` | `watch.Error.WatchCancelled` |
| `listener.Error.Unavailable` | `listener.Error.ListenerUnavailable` |
| `http.Error.Invalid` | `http.Error.InvalidHead` |
| `http_chunked.Error.Invalid` | `http_chunked.Error.InvalidChunk` |
| `http_chunked.Error.BodyLimit` | `http_chunked.Error.DecodedBodyLimit` |
| `http_chunked.Error.Truncated` | `http_chunked.Error.BodyTruncated` |
| `http_chunked.Error.Inactive` | `http_chunked.Error.ChunkedReaderFinished` |
| `http_chunked.Error.OutputTooSmall` | `http_chunked.Error.NoRoomForChunk` |
| `http_stream.Error.HeadLimit` | `http_stream.Error.HeadLimitReached` |
| `http_stream.Error.Truncated` | `http_stream.Error.HeadTruncated` |
| `http_write.Error.Invalid` | `http_write.Error.InvalidField` |

Any enum that includes these errors has the new names as well, such as `process.WaitError`,
`json_lines.Error`, `timezone.Error`, `net.TransferError`, `net.ReadyError`, `listener.Error`,
`udp.Error`, `dns.Error` and `http_exchange.Error`. `fs.Error` keeps its names, so one enum can include it and `net.Error`.

Write `float.sqrt(x)` for `sqrt(x)` (E384). It takes `f32` as well, and a number
below zero gives NaN where `sqrt` trapped with R008: test `x < 0.0` first where
that is a mistake. The trap name `negative_square_root` is gone.

`core:config` is the parser that was `core:config_arena`: `config.parse` fails
with `map.Error`, and `config.parse_located` with `config.Error` replaces
`config_detail.parse`. `core:config_arena`, `core:config_hashed` and
`core:config_detail` are gone.

`core:set`, `core:key_set` and `core:bitset` use the names of `core:map`; an old
name is E204:

| Before | Now |
| --- | --- |
| `set.create`, `key_set.create`, `bitset.create` | `new` |
| `set.size`, `key_set.size`, `bitset.count` | `len` |
| `set.has`, `key_set.has` | `contains` |

Remove the explicit `mut` argument (E111) from `text.byte_at`, `text.eq_slice`,
`text.hash_unstable`, `key_map.contains`, `key_set.contains`, `text_intern.find`
and `fixed_buffers.get`. `text.hash_readonly` is `text.hash_unstable`.

`NoRoom`, `Full`, `Empty`, `IndexOutOfRange` and `KeyNotFound` keep their names in
each core error enum and have one message each. Match the variant: the texts and
the numeric codes that a C caller sees have changed.

A library may now name the C it needs in its own `c-inputs.toml`. Existing
projects and locks do not change. A program that passes the objects of a library
by hand can drop the options and accept the library in its `crank.toml`:

```toml
[package]
allow-c = ["fast"]   # was: crank build ... --foreign-object ../fast/fast.a
```

`allow-unsafe` does not include this. Run `crank lock` afterwards. An older
compiler refuses the new lock and the new key.

An error result that is stored and never read is E151. Look at it, or write
`let _ = check(tag)` to ignore it on purpose.

`for` and `==` use only `Iterable` and `MutableIterable` of `base:iter` and `Equal`
of `base:equal`. A program that loops over a type with an `Iterable` of its own is
E223: write `import "base:iter"` and `impl iter.Iterable for Ring`, and remove the
own trait if nothing else uses it.

Remove the explicit `mut` argument from `map.contains` and `set.contains`. See
the [migration examples](collection-operations.md#migrating-callers) for
explicit type arguments and the operations that still need `mut`. Refresh
the lock after selecting the new toolchain. Existing half-open loops and
explicit element types for `buffer.reserve` need no changes.

## Install alongside the old snapshot

From the root of a clean Git checkout of the intended candidate, choose a
new destination outside the checkout. Compare the full commit with the one
you intended to test. These shell commands leave the old launcher on your path.

```sh
git status --short
git rev-parse HEAD
candidate="$HOME/crank-candidate"
python3 scripts/install.py "$candidate"
test "$(cat "$candidate/REVISION")" = "$(git rev-parse HEAD)"
new="$candidate/crank"
```

Stop on any error. See [local installation](local-install.md) for tool
prerequisites and PowerShell commands. For the commands below, PowerShell
users can replace `"$new"` with `python "$HOME\crank-candidate\crank"`.

## Rehearse a change

In an empty directory outside both trees, save this as `main.crk`. The
explicit type argument is still valid. Removing it is optional.

```crk test
import "core:unicode"

pub fn identity(comptime T: Type, value: T) -> T { return value }

fn main() {
    let n: i32 = 42
    print(identity(i32, n))
}

test "fold a key" {
    mut work = [7]u32 { repeat 0 }
    let count = try unicode.measure(unicode.Transform.Fold, "Straße", mut work[0..])
    assert_equal(count, 7)
}
```

```sh
cp main.crk before.crk
"$new" check main.crk
"$new" run main.crk
"$new" fix --list
"$new" fix type-arguments main.crk --diff
```

Review the preview. It should replace `identity(i32, n)` with `identity(n)`
because `n` already has type `i32`. Apply just this rule and check the result.

```sh
"$new" fix type-arguments main.crk
"$new" fix type-arguments main.crk --check
"$new" fmt --check main.crk
"$new" api main.crk --compare before.crk --effects
"$new" test main.crk --backend all
"$new" run main.crk
```

Both runs print `42`. The public interface stays unchanged and the test
checks a Unicode case expansion on all four engines.

## Check your project

1. Work in a copy or branch. In each project with pinned collections, run
   `"$new" lock --check` before building. Investigate changed inputs before
   regenerating a lock. Review dependency and permission changes separately.
2. Run `"$new" check` at the project entry. For a workspace, use
   `"$new" workspace check`. Resolve rejected syntax and ownership errors
   before optional rewrites. Keep explicit types if inference is ambiguous.
   Inspect E816 sites manually when a rule leaves them unchanged.
3. Compare public modules against the saved tree with [api --compare](module-api.md).
   The candidate reads both inputs. If it cannot check the old source, use
   interface listings saved with the old compiler for manual review.
   Investigate both `review` and `breaking` reports.
4. Rebuild into fresh directories for each deployed target. Run your tests,
   including denied grants and failure cases, and compare application output
   with the baseline. An unchanged source interface cannot establish binary
   compatibility. Test host bindings with the newly built artifacts.

Switch your path and editor launcher only after those checks pass. To roll
back, select the old launcher, restore the matching project and dependency
snapshot, and rebuild in a separate directory.
