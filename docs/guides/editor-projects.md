# Check project changes in an editor

## Connect a language client

Configure your editor's language server client with these settings. The
client launches the server when you open a Crank source file.

| Setting | Value |
| --- | --- |
| Executable | `crank` on your PATH, or the absolute path to the launcher |
| Arguments | `lsp` |
| Transport | Standard input and output |
| File pattern | `*.crk` |
| Project root | The directory containing the project's `crank.toml` |

If you run the launcher through Python, use Python as the executable and
pass the full path to the launcher followed by `lsp` as separate arguments.
The server waits for the client's initialization message. A terminal with
no client attached will appear idle.

Open the [project entry](../reference/project-entry.md). Temporarily
misspell a local variable at a use site, then undo the edit. The unknown
name diagnostic should appear and clear without a build. To run tests
from VS Code, copy the [task template](../../tools/editor/tasks.json) into
`.vscode/tasks.json` in a trusted project. The test tasks use saved files
and report source locations in the Problems panel.

To run part of a file's tests, choose **Crank test current file (filtered)**.
VS Code asks for a piece of a test name and runs
`crank test FILE --filter TEXT --backend all`, so only the tests whose name
contains that text run, on all four engines. The text is case-sensitive and
is passed as one argument, so spaces need no quotes. If no test name contains
it, the task fails and says so. Leave the prompt empty to run every test.
Copy the template's `inputs` entry along with the task: the prompt is
defined there.

## Show syntax diagnostics while the project loads

Clients can set `capabilities.experimental.crankSyntaxDiagnostics` to
`true` in the `initialize` request. Check that the response also sets
`capabilities.experimental.crankSyntaxDiagnostics` to `true`. Otherwise
continue with standard LSP notifications alone.

For each Crank source opened with `textDocument/didOpen`, the server can
send a `crank/syntaxDiagnostics` notification before checking imports. Its
`params` contain the opening document's `uri`, `version` and a list of
`diagnostics` using the negotiated position encoding. An empty list means
the buffer parsed. Names, types, ownership and project permissions still
need checking. The parser can skip the preview if it reaches a recursion
limit. Clients should always accept the full result without a preview.

Display the preview separately from project diagnostics, only for the
currently open URI and matching document version. Discard it on edit,
close or receipt of `textDocument/publishDiagnostics` for that URI. Use the
standard notification for the complete result and for code actions.
An immediate edit or save can replace the pending opening check with a
check of the latest text. A request between them still sees the text
current at that request.

## Projects and live diagnostics

The editor treats each open
Crank source as an explicit entry. An imported file can also have diagnostics
when checked on its own. Opening the parent workspace does not give a member
another member's collection roots, permissions or lockfile.

Opening an existing `main.crk` first can save work on the first edit.
On the first refresh, if that file sits beside `crank.toml`, imports a
`core:` module and is the only open document, the server can keep checked
modules for reuse. If the check fails or reports diagnostics, the server
discards that store and runs the ordinary analysis. Enabling
`initializationOptions.checkItemDocs` also selects the ordinary analysis.
The first navigation request can still need to build an index. See the
[opening and navigation measurements](../reports/build-watch.md#editing-before-navigation-in-453).

With that project still open, reopening a sibling import can reuse its
checked dependencies. The server checks the reopened file as a separate
entry, including its tests. A second project can also reuse matching
bundled modules after resolving its own imports, permissions and lockfile.
Both optimizations work with standard clients. They require space in the
current server's store and do not persist across server restarts.

Before semantic requests the server rechecks recorded disk inputs, including
paths where an import or target variant was missing. This also handles
changes made without a file watcher notification. Unsaved source buffers
continue to supply their text. Saving a new file can still affect which
target variant the compiler selects.

After an edit the server checks the modules that the edit can reach and
publishes the result. Edits that arrive faster than that are checked together,
as the newest text. The names, types and references of a new text take longer:
the server collects them while you pause, and a request such as hover waits for
them.

Signature help highlights the current parameter of the innermost call,
including its `mut` or `ref` mode. For example, after `fs.read_at(mut file,`
the highlighted parameter is `into: mut []u8`. The next one is `position: u64`.
Commas in nested calls, literals and comments do not advance the argument.
For a closed generic call, the argument count tells the editor whether to
skip the leading `comptime` parameters. While typing, the editor keeps
those parameters active until the arguments rule them out. For example,
a numeric literal cannot supply a `Type` parameter.

While a call is incomplete, signature help for a qualified import can
read its declaration from the current buffer of the imported module. Completion
can still offer unchanged names from the last analysis that parsed.
The first hover over a function after an edit and a rename both need information
from the whole program. A request that the editor cancels gets the error `-32800`.

## Choose a quick fix

Request a quick fix at the highlighted diagnostic. Each requires a single
current diagnostic in that document and a successful check of the edit
against the open buffers. Review the proposed change before applying it.

- **Replace field with …** (E107) corrects a record member access only
  when the compiler suggests one visible field and the spelling differs
  by one insertion, deletion, substitution or adjacent swap. It leaves
  initializer labels alone.
- **Bind writable result with let** (E170) moves `mut` from the declaration
  to the call result. It applies to an unannotated local initialized by a
  direct or qualified call returning a writable view. It preserves an
  existing `try` and never inserts one. A conflicting borrow prevents the fix.
- **Borrow field value with ref** (E714) borrows a named place when
  initializing a reference field. It can handle shorthand, member access
  and indexed places. The checker verifies the borrow before the editor
  offers the edit.

**Call … as a function** can repair a call written on a value. If the
trait `Add` declares `add(self: mut Self, n: i32)`, the fix for
`x.add(2)` is `Add.add(mut x, 2)` (E228). For a function in a module
imported as `ops`, `x.read()` can become `ops.read(x)` (E295). A
`ref` parameter borrows the argument directly. The fix requires a simple
name, an unambiguous target and a successful check of the rewritten call.
Comments in the argument list stay in place.

If E110 reports an immutable local at an assignment or an explicit
`mut` argument, **Make local binding mutable** changes the declaration
from `let` to `mut`. For example, when `bump(mut count)` needs to update
`count`, the edit changes `let count = 0` to `mut count = 0`. It follows
the resolved name to its declaration, even in a nested scope. Use this
only when the binding should allow writes. Parameters and read-only views
are excluded.

If E111 says a parameter requires `mut`, request a quick fix on the
argument name. **Add mut to argument** changes a call such as `bump(count)`
to `bump(mut count)`. Apply it only if the function should be able to
change `count`. The fix leaves the declaration alone and only applies
to a bare name. Fields, indexed expressions and explicit `ref` arguments
need a manual edit.

This action also applies to the first argument of operations such as
`buffer.push`, `byte_builder.clear`, `slab_clear` and `arena_remaining`.
For example, the editor can change `try buffer.push(items, value)` to
`try buffer.push(mut items, value)`. It leaves the declaration and error
handling alone. If a live view prevents the write, the diagnostic still
explains the argument mode but the editor offers no edit.

If E111 says a parameter does not accept `mut`, request a quick fix on
the `mut` keyword. **Remove mut from argument** changes `show(mut count)`
to `show(count)` for a parameter declared as an integer, float or `bool`.
For a read-only slice parameter such as `data: []u8`, removing `mut`
lets the call borrow the data without copying it. The fix requires a
bare name separated from `mut` by spaces or tabs. For a `ref` parameter,
write `ref count` yourself.

**Wrap argument in view** changes a name such as `word` to `view(word)`
when a call expects `[]u8` and gets a `str` variable (E103). It also helps
when a generic function expects `[]T` and cannot infer `T` from an array
(E360). For example, `first(view(table))` lets the compiler infer the
element type. A read-only slice borrows the storage without copying it.
Keep passing the name alone when the compiler already knows the element
type and accepts the array directly.

**Propagate call error with try** inserts `try` before an unhandled call
(E151) or a call whose result needs unwrapping (E103). For example,
`let n: i32 = load()` becomes `let n: i32 = try load()`. The enclosing
function must already accept the error. Choose this edit when the caller
should receive the failure. Write a `catch` handler yourself to recover
locally or add context.

After saving, **Transfer ownership with move** is available when E160
requires an explicit transfer of a named owner. For example, it changes
`consume(items)` to `consume(move items)`. It also works on the whole
initializer of a local or the whole value of a return. Apply it only when
the recipient should take ownership. A later use or a pending deferred
call that still needs the owner can prevent the transfer.

The server checks the proposed edit in memory with the open buffers.
It withholds the fix if the check cannot finish or any errors remain.
For example, a `let` binding is immutable, and a view used after the call
can prevent a mutable borrow. Check the [argument modes and lifetimes](../reference/agent-quick-reference.md#parameters-ref-mut-move)
before changing the binding or moving a view's last use.

## Refresh imports and workspace references

The editor reads `crank.toml` and `crank.lock` from disk. Save a manifest
before expecting its policy to change. Configure the client to send
`workspace/didChangeWatchedFiles` for `*.crk`, `crank.toml` and `crank.lock`,
including files written by command-line tools. A save notification for
either configuration file also rechecks open entries.

Find references and rename also scan unopened files in the workspace.
Before reusing a scan, the server compares the source text, the named
collection roots the importer used and the files selected for its imports.
It also checks which target variants supply the module interface and
revalidates pinned imports against the current lock and source bytes.
This catches a remapped collection, an incompatible target file, a changed
line ending in a pinned module or a redirected symlink even if the client
missed the notification. Keep file watching enabled to refresh open entries
and detect permission changes.

On the first edit, the server can reuse syntax it parsed when opening the
project. Each module check and navigation index receives its own copy for
the same path and source text. The server still resolves imports and
checks the bytes of pinned files. If the text changes or the syntax has
left the cache, it parses the current text.

If you use Find References on an imported name and then edit its
declaration, the server can collect locations while checking the open
importer for the first time after the edit. Only the most recently
queried importer is eligible. The server discards unused locations on
the next refresh. Later edits collect locations on demand.

Find References can retain checked modules for one unopened importer.
When the caller and declaration are both open, the first query across
those files can fill the slot with a direct importer of the declaration.
This lets the next edit reuse work from the first query. A query within
the declaration file can still use the ordinary index until an edit.
The server rechecks the importer against the
current buffers and disk files on each request. When the module index
cannot answer, the server analyzes the whole importer. Rename always
uses the whole index for unopened files. Closing a document or refreshing
workspace discovery clears the extra store.

Open source buffers take precedence over source files on disk. For pinned
imports the server compares the UTF-8 bytes of the buffer with the saved
pin. Even a change between LF and CRLF can trigger E802. Keep the editor's
line endings consistent with the checkout.

To reproduce this with a [local collection](local-dependencies.md), open its
consumer and change a return value in the imported source without saving.
The consumer reports E802. Revert the edit or close the buffer without
saving to check the original file again. To adopt a change, save and review
the source, then explicitly update the consumer's pin. Another member
using the same source keeps its own pin. The editor never writes the lock.

Save a Crank source file to run ownership checks on it and its open
importers. For a loan conflict, follow the related locations to the storage,
borrower and last explicit use when available. Clients without related
location support show these notes in the diagnostic text. Editing refreshes
the diagnostics. Save again to repeat the full ownership check.

Hover over the opening bracket of an indexed access to see why the native
backend retains a bounds check. The server uses the current buffers and
computes the report on demand. A missing hover can also mean the program
could not be lowered.

## Omit a buffer element type

Choose **Omit inferred buffer.reserve element type** on a call such as
`buffer.reserve(u8, mut space, capacity)` where the destination already
determines the element type. The edit keeps `mut` explicit and produces
`buffer.reserve(mut space, capacity)`. The editor checks the edited
source in memory and compares the lowered calls. It keeps the original
type if inference fails, the enclosing function is generic, the call is
ambiguous or removing the type would discard a comment.

## Omit inferred comptime arguments

Place the cursor on `keep(i32, x)` and choose **Omit inferred comptime
arguments** from the editor's refactoring menu. The edit produces
`keep(x)`. The type of `x` selects the same `i32` specialization.

```crk test
fn keep(comptime T: Type, x: T) -> T { return x }

fn run(x: i32) -> i32 { return keep(i32, x) }

fn main() { print(run(7)) }
```

```text
7
```

The caller must be a non-generic function. The generic function can be
local, selected with `import library.{keep}`, or called through a module
name or alias. For example, `chosen.keep(i32, x)` becomes
`chosen.keep(x)`. The editor checks that both calls resolve to the same
source declaration and edits only the caller.

Each explicit numeric or boolean type must
follow directly from a named scalar argument. The call must fit on one
line and contain no comments. The editor checks the proposed edit in
memory and compares the specialization, argument bindings, result type
and inferred effects of the lowered calls. It withholds the edit for stale
or invalid source, tracked effects in the callee, and calls involving
borrows or ownership transfers.

Keep the type in `keep(i32, 7)` when the literal is the only clue. A
numeric literal supplies no type for inference. A result annotation
can sometimes supply it, but the action requires the arguments themselves
to do so. For the compiler's wider rules, see
[Generics and comptime](../reference/agent-quick-reference.md#generics-and-comptime).
