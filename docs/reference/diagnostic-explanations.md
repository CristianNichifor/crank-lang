# Explain a diagnostic

Copy the code from a compiler message such as `error[E172]` and run
`./crank --explain E172`. The lookup works offline, accepts lowercase
codes and needs no source file. Use the original message to find the
binding, field or call that caused the diagnostic.

For example, the [split example](../../tests/reject/views-split-mut-local-whole.crk)
lends one half to a task. The next task tries to borrow the entire split
while that loan is live. Join the first task before lending the whole split,
or give each task a disjoint half.

```sh
./crank check tests/reject/views-split-mut-local-whole.crk
./crank --explain E172
./crank --explain E172 --json
```

The first command deliberately fails. Editors can read `issues[].code`
from `crank check FILE --json` and pass it to `--explain`.

For a stale lock or a project discovery failure, read `diagnostics` even
when `issues` is empty. A host error such as a missing file can have no
compiler code. For E160, show the issue at the rejected use and follow
`issues[].notes` to the move site when available. Run
`crank --explain E160` for general guidance.

The installer includes the reference pages used by offline explanations.
The example source files under `tests/` require a checkout.

| Question | Codes | Further reading |
| --- | --- | --- |
| Who owns the value after a move? | E160, E331, E332 | [Ownership and cleanup](agent-quick-reference.md) |
| Can two calls borrow these parts? | E112, E172, E715 | [Stored views](stored-views.md) |
| Which method signatures support indirect calls? | E228, E710, E711 | [Borrowed dispatch](borrowed-dispatch.md) |
| Can this value cross the C ABI? | E210, E325, E389 | [C interop](c-interop.md) |
| Which loops accept this collection? | E103, E390, E391 | [Iteration](iteration.md) |
| Can a worker run this task? | E301, E304, E305, E309 | [Wasm workers](wasm-workers.md) |
| Does this host provide the operation? | E208, E209, E410, P001 | [Profiles](resource-profiles.md) |

A task can be legal and still run on the caller. Use
`./crank effects FILE --target wasm` to see the compiler's task report.
To inspect retained native bounds checks, use
`./crank --explain-checks FILE --json`. The original `./crank bounds FILE`
command keeps its existing report.

With `build --verify-ir`, the C emitter compares the element checks in each
generated function with the recorded index sites. Every check needs a known
reason, a missing fact, a suggestion and a source position. Verification
uses a one-column span without reopening the source. The CLI expands it to
the closing bracket when the source is available. Generic copies are checked
individually before the CLI groups them by source location. This audit covers
element indexing. Slice range checks use separate lowering.

## Output contract

`--explain CODE --json` writes one object to standard output. Its
`schema` is `crank.diagnostic_explanation`, its `version` is 1 and
`code` is the uppercase input. On success, exit status 0 accompanies
`ok: true`, a `summary`, a `reference` and a `suggestion` that is null
when no specific remedy is available.

The `reference` is a path relative to the toolchain root, the directory
that holds the `crank` launcher. It uses forward slashes on every host.
Text mode ends with `See` and the same page. Run from the toolchain root
it prints the relative path. From any other directory it prints the
absolute path, so the line opens the page from a project elsewhere.

A [local installation](../guides/local-install.md) contains the registry
and each page an explanation can name, with the committed bytes. Those
pages also link to tests, design notes and the specification. Follow
such links in a source checkout, where those files live.

The lookup uses the [diagnostic registry](../design/design-order.md#3-diagnostic-code-registry)
and additional summaries for checks whose registry entries only assign a
range. A reservation alone supplies no explanation. An unknown or malformed
code returns exit status 1 with `ok: false` and an `error` string. In text
mode that message goes to standard error. Missing command arguments use
the normal CLI usage error.
