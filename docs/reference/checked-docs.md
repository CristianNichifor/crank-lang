# Checking item documentation

Run `./crank test FILE.crk --docs --check-items --json` to check a file's
documentation and run marked examples from attached item blocks. Detached
blocks produce E820. The ordinary `--docs` command still discovers legacy
examples without checking attachment.

The JSON report includes resolved links, rendered constants and locations.
Lines and columns start at one. `byte_offset` starts at zero, `byte_length`
counts UTF-8 bytes from the original file, and `length` counts source
characters. Item locations point at the declaration's first token, and
`documentation_span` covers the attached comment block. Example spans cover
the opening through the closing code fence. Example IDs use the file, the declaration kind and name, its occurrence
among declarations of that kind and name, and the example's ordinal within
that declaration. Moving the documented item within its file preserves its
example IDs when those ordinals stay the same.

```crk test
const MAX_BATCH: i32 = 8

/// Returns the smaller of [MAX_BATCH] ({MAX_BATCH}) and the requested count.
fn batch_size(count: i32) -> i32 {
    if count < MAX_BATCH { return count }
    return MAX_BATCH
}

test "limit batch" { assert_equal(batch_size(9), 8) }
```

- **E820** Keep the `///` block directly above a top-level declaration.
  A blank line separates the comment from its item.
- **E821** Check that a link names a visible declaration or member.
  Use Markdown code spans or escape the opening bracket for literal text.
- **E822** Put the name of a scalar or string constant inside braces.
  The documentation tool does not evaluate arbitrary expressions.

## Check links without running examples

Use `./crank check FILE.crk --check-items` or
`./crank build FILE.crk --check-items` to validate attachment, links and
constant mentions in the entry file and its selected user imports. These
checks read current documentation even when a cached result can be reused.
When a name has one close, visible spelling, CLI and editor diagnostics
suggest the same replacement. Machine-readable diagnostics include it as
`replacement`. The flags are opt-in. Plain builds do not run documentation
examples.

Use `./crank doc FILE.crk --json` to inspect one file without executing it.
For a bundled module with source, use its import name, as in `./crank doc core:fs --json`.
The report includes the items, resolved mentions, diagnostic spans and
example IDs. Use `--target wasm` when the documentation refers to Wasm
variants of imported declarations.

## Editor diagnostics

To validate item documentation in unsaved buffers, start `crank lsp` with
`"initializationOptions": {"checkItemDocs": true}` in the LSP initialize
request. The server reports E820–E822 and offers a quick fix when it finds
one close, visible spelling for an unresolved name. It rechecks links and
substitutions after edits to the document or its imports. A symbol rename
edits code references, and the next diagnostics identify any documentation
links that still use the old name.

Editor diagnostics check prose and attachment without extracting or running
examples. Run the documentation test command to check the fences.

Only marked test fences run. Prose and links have no effect on generated
code. See the [documentation rules](../design/full-language-spec.md#verified-documentation).

## Verification gate

Run `./crank verify --phase docs --checked-docs PATH` to validate checked
item documentation and run its examples without running the rest of the
conformance suite. Repeat `--checked-docs` to select more source files or
directories. Directories select `.crk` files recursively. `verify --checked-docs PATH`
adds the same gate to a normal verification run. With `--parallel`, the
coordinator runs documentation once before launching the shards.

Runnable examples use the interpreter, native, Clang Wasm and Direct Wasm
engines. A `crk test no-run` fence is checked without executing it. Ordinary
fences and legacy Markdown examples remain available through `test --docs`.
The verification runner captures output and passes input from an explicit
`input` fence. It respects tighter project stdio permissions and grants no
other host effects, even when the source manifest permits them.

The evidence directory contains `checked-docs.json`. Its example IDs use
the repository-relative source path where possible and the same declaration
identity and ordinal as checked item documentation. Overlapping inputs
select each example once.
