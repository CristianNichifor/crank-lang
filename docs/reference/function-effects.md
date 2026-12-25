# Function effect summaries

`function_effects.compute_function_effects(ir)` computes deterministic
per-function may-effect summaries from lowered IR. It is an observational
analysis only: it does not annotate IR, reject source programs, or certify
purity. The result uses version 1 fields `may_mutable_state`, `may_io`,
`may_allocate`, `may_release`, `may_allocator_mutation`, `may_foreign`,
`may_unknown`, `may_trap`, `may_diverge`, and sorted `reasons`.
The `origins` object records one witness per possible effect. Each witness
has an `operation`, a `call_chain` of lowered functions, and the originating
`file`, `line` and `column`. Files inside the project are relative to the
entry source directory.

Effects propagate across the call graph, including recursive calls.
Unknown nodes, intrinsics, and foreign calls carry unknown and possible
side-effect flags.
Owned parameters and locals may be released during cleanup, even when source
code has no explicit `drop`. Destroying a value is a call of its `Cleanup` body and
of those of the values it holds, so a function that may destroy such a value has
the effects of that body; a function that only moves the value on is counted too.
Mutable formals and `mut` call arguments count as
possible state writes. `identity_token()`, `live_allocations()` and a clock
read observe runtime mutable state.

These flags do not describe exact execution paths. `may_trap` and
`may_diverge` are separate from effects on state and resources. A false value
does not prove termination, absence of resource exhaustion, safety for
autovectorization, or general purity. Consumers must not infer purity from
absence of a `mut` formal or `using` declaration.

## Editor signatures

`crank lsp` shows inferred effects beside the signature of a resolved concrete
function in hover and signature help. The server computes the summary on
the first such request for a checked buffer and reuses it until that buffer
or one of its imports changes. When an incomplete edit requires signature
help to reuse a previous signature, it omits the effect summary.

## Named uses

The report of the command also has `uses` for each function: the outside
facilities it can reach, each with a shortest chain of calls that ends at the
host function. The names are `files`, `anywhere`, `process`, `network`, `listen`, `random`,
`input`, `output`, `args`, `env`,
`clock`, `threads`, `extern` (a call into C) and `unsafe` (an `unsafe` block), as in
[Enforced permissions](../design/enforced-effects-design.md). For example:

```json
"uses": {"output": ["main", "leaf", "Drop__Noisy__drop", "print"]}
```

A function counts where it is called or named as a value, and a `Cleanup` body
where a value may be destroyed. A call through a plain `fn` value adds nothing,
because the code that named the function already counts. In this list a call
through an `own fn` or `ref fn` value also counts as a call of the closures it
may run. Functions are listed by their lowered names.

`libraries` groups the uses by the library that owns the source: one entry per
collection of `crank.toml`, and `project` for the rest. The import decides the
owner (SPEC.md, "Permissions per library"); `(no library)` marks an unclear one. `base:` and
`core:` have no entry, because what they do counts for the code that calls them.
Only code reachable from `main`, an export, a C callback or a test is grouped,
and tests do not count for `project`. A call made through a parameter counts
for the code that supplied the closure, the function or the type argument, not
for the library that makes the call. Where the compiler cannot tell, it counts
for both. An entry `unknown` names a builtin that has no name yet.

With a `[permissions]` table in `crank.toml`, `refused` names for each library the
uses that its list does not allow, each with the help line of E410. The report is
printed and the exit status is 0 in that case too; `crank check` is the command
that fails.

## Tasks

`tasks` has one entry for each `spawn`, with its function, line and handle. `"runs":
"pool"` comes with `beside`, the tasks that a native build with `--threads N` runs
at the same time. `"runs": "caller"` comes with `because`, for example `it calls
print on line 8` or `line 22 waits for it, and no other task is spawned before
that`. The result of the program is the same in both cases (SPEC.md, "Structured
tasks").

Some entries also have `file_read`, describing a call of the bundled `fs.read`
or `fs.read_at` with simple arguments, possibly through functions that only
forward their parameters and return the call's result. The object names the
`operation` and the zero-based `file_argument` and `buffer_argument` positions
in the spawn call. It describes a possible read of the open file through a
mutable `FileAccess` parameter. The read can advance the file position and
write into the buffer. Calls with other effects, complex arguments or forwarding
that the analysis cannot recognize omit the field. The report does not establish
that the handles name distinct regular files. By default these spawns run
on the caller. The analysis changes neither scheduling nor permissions.

### Parallel file I/O

Run `./crank effects tests/support/parallel-io.crk` to inspect a group
with two reads and two writes. Each statically eligible spawn has an
`io_candidate` object in `tasks`. The usual `runs` and `because` fields
describe the default build, which keeps file calls on the caller.

| Field | Meaning |
| --- | --- |
| `kind` | `guarded_io_pair` for two calls or `guarded_io_group` for 3 to 32 calls |
| `operation` | Bundled operation, `compute`, `user_file`, `net.user_grant`, `net.user_pipe`, `net.user_read_half` or `net.user_write_half` |
| `companions` | The other spawns in source order, each with `task` and `line`. A pair has one array entry. |
| `condition` | Build and runtime requirements for the entire group |
| `fallback` | `caller in spawn order` if dispatch is refused |

Check `io_candidate` when considering [`--parallel-io`](../design/threads-and-task-io.md#parallel-file-io).
The separate `conditional` and `file_pair_excluded` fields in the
effects report describe the narrower file options below. For instance,
a read in a mixed group can have both `file_pair_excluded` and
`io_candidate`.

With `--parallel-io --build-facts`, `build.json` lists selected spawns
in `guarded_io`. Each entry's `conditional` object has the same fields as
`io_candidate`. Neither report observes live descriptors or records whether
a worker ran. See the [Windows held file requirements](../design/threads-and-task-io.md#windows-file-reads)
for all four operations.

### File read pairs

Each eligible read has a `conditional` object. It identifies the
other reads in the same scope, even when another branch reuses the names.

- For two reads, `kind` is `guarded_file_read_pair`. The `companion` and
  `companion_line` identify the other spawn.
- For three to eight reads, `kind` is `guarded_file_read_group`. The
  `companions` array lists the other spawns in source order. Each item
  gives the handle name in `task` and the source line in `line`.

All entries keep `"runs": "caller"` and their ordinary `because` text.
Normal builds run file reads on the caller, including with `--threads`.

The `condition` describes `crank build --target native --threads 2 --parallel-file-reads`.
Use this option on hosted Linux, macOS or Windows with stable files when access-time
ordering may vary. See the [read pair rules](../design/threads-and-task-io.md#t3a-guarded-read-pairs).
The compiler requires two to eight
adjacent direct reads in a `join_all` scope with `task.parallel(host)`,
independent loans and implicit joins in spawn order. Runtime checks include
read rights and distinct regular files identified through the held descriptors.
Aliases such as hard links, unknown identity or an unavailable worker lead to
the stated `fallback` of caller execution in spawn order. The report examines
no live files and gives no evidence that a worker ran.

A group of forwarding reads under `time.cancel_after` can qualify for
[shared deadlines](../design/threads-and-task-io.md#file-read-deadlines).
Its `conditional` object also has `"deadline": true`. The build needs
`--file-read-deadlines` together with the options above. A stop observed
before dispatch prevents worker execution. The caller still joins in
spawn order.

For a recognized read outside an eligible group, `file_pair_excluded` gives
one reason, such as a forwarding call or an intervening statement. A direct
read with complex arguments may have this explanation even when it lacks
`file_read`. Unknown calls and writes receive neither field. These
optional fields leave the version 3 scheduling fields unchanged.

### File write groups

For an eligible top-level `join_all` group of two to eight literal
`fs.write` calls, `conditional.kind` is `guarded_file_write_pair` or
`guarded_file_write_group`. The companion fields have the same shape as
for reads. Default scheduling remains on the caller. A
`--parallel-file-writes` build records the selected sites in
`build.json` under `guarded_file_writes` when build facts are enabled.
The report and build facts cannot check storage budgets or observe
dispatch. Read the [caller obligations](../design/threads-and-task-io.md#guarded-writes)
before enabling this option.

## Command

Run `python crank effects FILE` to print a deterministic JSON report with
schema `uni.function_effects` and version `3`. The command parses, checks, and
lowers the source before analysis. It does not create an interpreter or invoke
the program, native foreign functions, or allocator callbacks. The report is
informational and does not authorize optimization or rejection decisions.
