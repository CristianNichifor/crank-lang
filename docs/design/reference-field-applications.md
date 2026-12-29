# Reference fields in the formatter and build tool

Status: built.

- Built: [formatter](../../applications/formatter/README.md) and [build tool](../../applications/build_tool/README.md) refactors using concrete reference fields.

These applications use the existing [reference-field rules](../reference/stored-views.md#reference-fields).
The measurements compare against `ff42617a3` on x86-64 Linux, using Clang 22.1.8 native
release builds and Valgrind 3.22.0.

## Changes at call sites

The formatter's `Code` carries a token slice for frequent parser accesses
and a reference to the scan's comment buffer. Only layout converts comments
to a slice. The parser and tree constructors take `ref Code`, removing two
by-value arguments per formatted file. The tree stores one copy of the metadata,
and layout takes `Code` by value before unpacking its slices once for the loop.
On native64, `Code` goes from 48 to 40 bytes and `Parser` from 136 to 128
bytes. Neither version copies token or comment contents at those call sites.

The build tool's `Build` borrows the `Host` and parsed `Plan` and owns the
state it updates. The execution paths pass a single shared or mutable
`Build` as appropriate. The list and validation paths still work directly
with the plan since they run before build state is initialized.

| Execution helper | Parameters before | Parameters after |
| --- | ---: | ---: |
| `recipe_digest` | 3 | 2 |
| `is_fresh` | 5 | 3 |
| `save` | 3 | 1 |
| `look_at` | 5 | 3 |
| `take_down` | 5 | 3 |
| `make` | 4 | 2 |
| `seen` | 4 | 3 |
| `build_all` | 4 | 2 |
| `build_together` | 5 | 3 |
| `dry_run` | 4 | 2 |
| Total | 42 | 24 |

`Build` grows from 152 to 168 bytes on native64. Both versions already pass
`Build`, `Host` and `Plan` by reference wherever those helpers use them, so
there are no by-value copies of these records at the affected call sites.

## Measurements and agreement

| Native workload | Allocations before | Allocations after | Instructions before | Instructions after |
| --- | ---: | ---: | ---: | ---: |
| Formatter directory rewrite | 81 | 81 | 6,445,525 | 6,445,943 |
| Build tool dry run | 739 | 739 | 774,678 | 774,800 |
| Build tool clean sequential build | 1,088 | 1,088 | 5,573,621 | 5,567,985 |
| Build tool up-to-date sequential build | 870 | 870 | 5,050,071 | 5,049,844 |

Build each revision with `./crank build applications/APP/main.crk --target native
--release -o OUT` for `formatter` and `build_tool`. Run each executable from the
same working-directory path with `LC_ALL=C`, recreating the fixture between
runs. Count instructions with `valgrind --tool=cachegrind --cache-sim=no
--branch-sim=no` and allocations with `valgrind --tool=memcheck`. The counters
include startup and library work in the parent process. Child commands are
outside those counters. Record sizes come from `module.layouts.json`.
Argument copy counts describe the source and emitted C interfaces, before
any copies the C optimizer might eliminate.

This Python generates the two workloads. Run the formatter in its directory
with `.` and the build tool in its directory with `--dry-run` or no arguments.
For an up-to-date run, build once before attaching Valgrind.

```python
from pathlib import Path

formatter = Path("formatter-input")
formatter.mkdir()
text = "".join(
    f"fn f{i}(a:i32)->i32{{\n   let x=a+{i} // add   \nreturn x*2\n}}\n"
    for i in range(200)
)
(formatter / "lf.crk").write_bytes(text.encode())
(formatter / "crlf.crk").write_bytes(text.replace("\n", "\r\n").encode())
(formatter / "invalid.crk").write_bytes(b"fn main(")

build = Path("build-input")
build.mkdir()
plan = "".join(
    f"target t{i}\n" + (f"    needs t{i - 1}\n" if i else "")
    + f"    inputs input\n    outputs o{i}\n    run cp input o{i}\n"
    for i in range(32)
)
(build / "build.targets").write_text(plan)
(build / "input").write_bytes(b"input bytes\n")
```

The before and after runs agree on formatted bytes, exit status, stdout and
stderr. The build tool also agrees on outputs and the state file for list,
dry run, sequential build, unchanged build, `--jobs 2` and a failing job
(replace `cp input o16` with `false`). The 32-target chain makes command order
deterministic. The existing build-tool oracle exercises concurrent jobs on
graphs with independent targets. The formatter's repository and damaged-file
comparisons check against `crank fmt`, including a Direct Wasm WASI build.

The formatter also produced identical files, stdout, stderr and status on
all 512 `tests/pass/*.crk` files copied into a directory and run with
`--skip-invalid .`. Keeping the token slice in the parser and unpacking
layout's by-value `Code` brought both measured workloads within 0.007% of the
original instruction count.

| Formatter version | Generated fixture instructions | Corpus instructions |
| --- | ---: | ---: |
| Original | 6,445,525 | 223,970,145 |
| References to both buffers, layout by reference | 6,487,572 | 225,190,054 |
| References to both buffers, layout by value with local slices | 6,453,944 | 223,979,256 |
| Reference to whole scan, token slice in the tree | 6,466,825 | 224,472,044 |
| Reference to comments, token slice in `Code`, layout by value with local slices | 6,445,943 | 223,972,650 |

A second version borrowing the whole scanner result also tried keeping that
reference in the tree. It shrank `Code` to 24 bytes and executed 6,489,589
instructions on the generated fixture. The formatter and build tool are
outside the Cachegrind benchmark's workload list. Running the changed-path
benchmark selector on this change with `--base ff42617a3 --list` also reports
`suites: none`.

## Minimal probes

Each Crank block can be saved as a file and run with `./crank check FILE.crk`.

An inline slice conversion in a record literal is E714. A named slice works
because the field borrows a slice or array binding.

```text
type Code { tokens: []i32 }

fn main() {
    let tokens = [1]i32 { 1 }
    let code = Code { tokens: view(tokens) }
    print(code.tokens.len)
}
```

Returning a record containing a by-value parameter that holds a reference
field is E713. Making the parameter `ref Code` gives the return a tracked
read-only origin. With that change the following program is E171 at the
call, because the origin is a temporary. Binding the literal first with
`let code = Code { source: ref source }` and using `wrap(code)` passes on all
four backends.

```text
type Code { source: ref i32 }
type Tree { code: Code }

fn wrap(code: Code) -> Tree { return Tree { code } }

fn main() {
    let source = 1
    let tree = wrap(Code { source: ref source })
    print(tree.code.source)
}
```

A reference to a buffer still has to be converted to a slice to call an API
that takes a slice. `length(code.tokens)` is E103. Writing
`length(view(code.tokens))` works.

```text
import "base:mem"

type Code { tokens: ref Buffer(i32) }

fn length(tokens: []i32) -> usize { return tokens.len }

fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let tokens = try buffer.reserve(i32, mut heap, 0)
    let code = Code { tokens: ref tokens }
    print(length(code.tokens))
}
```

A record with a view cannot be the pointee of a reference field. The first
pair below gives E172. The tree instead stores its view-carrying metadata
by value. A writable reference to a buffer is also E172. The build tool's
plan-validation helpers keep passing their shared growable problems buffer
with `mut`. A `mut []i32` field would permit element writes but could not
grow that buffer. The separate restriction on aliasing a writable view
after a call still reproduces in
[`view-record-lent-writable-view.crk`](../../tests/reject/view-record-lent-writable-view.crk).

```text
type Input { text: []u8 }
type Code { input: ref Input }
fn main() {}
```

```text
type Checks { problems: mut Buffer(i32) }
fn main() {}
```

## Generic reference fields

Before slice 3, even this unused declaration failed with E172. The formatter already knows its
token type, the build tool already knows its plan and host types, and there
are no call sites in either application that need this generalization.

```text
type Code(comptime T: Type) { tokens: ref Buffer(T) }
fn main() {}
```

The I1 SQLite wrapper has a second use for an existing concrete reference
field. Its `prepare(db: ref Database, sql: []u8) -> Error!Statement` returns a
`Statement` holding `db: ref Database`. The native test keeps the connection
live through statement cleanup. Binding BLOBs copies bytes into storage
SQLite can retain, and row access copies a SQLite view whose storage is
invalidated by stepping, resetting or finalizing. These are SQLite lifetime
constraints. The wrapper provides no call site for a generic reference field.
These three applications justify concrete reference fields.

### Borrowing a key and value together

[CSV counts](../../applications/csv_counts/main.crk) ranks unsigned counts,
while [HTTP compaction](../../applications/http_service/items.crk) writes the
contents of owning byte buffers. Each used to call `map.key_of` by passing
both the map and its entry. That API relies on the caller choosing the
right map. The [pairs view](../reference/map.md#iteration) binds the two
at the source. It holds a shared reference to the original map. Each step
returns the matching key slice and a shared reference to the value.
Existing map iteration still returns the original entry.

The concrete prototype required two nearly identical 14-line adapters.
A callback using `Option(E)` passed the same type checks but added 21 lines
in the applications for captures and error propagation. The generic version
adds one binding per application, removes three manual key lookups and
keeps ordinary loop control and error propagation. It avoids copying an
owning buffer into a result. The HTTP writer still needs an explicit
`view(entry.value)` when passing the buffer as bytes.

The KV store is a separate case. Its read-only key scans can already
iterate a borrowed map without this feature. Borrowing the store could
change when it releases memory, so it was excluded from this comparison.
