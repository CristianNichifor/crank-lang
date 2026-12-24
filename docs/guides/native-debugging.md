# Inspect a native Crank program with GDB

A debug build names parameters and locals as the source does. Any debugger
that reads DWARF shows them, without an adapter:

```text
$ gdb out/program
(gdb) break buffers.crk:15
(gdb) run
(gdb) info locals
sum = 0
```

Temporaries of the compiler are left out. A name keeps its generated form,
such as `u_errno_4` or `arg_errno`, where C cannot take the source name:

- it is a C keyword or a macro, for example `errno`, `stdin`, `NULL` or `int`;
- the C code of that function already uses the name for something else;
- a nested binding of the same name hides it while the C code still uses it.

A `ref` or `mut` binding is a pointer in C, so plain GDB needs `print *held`.
Where the name was refused, `print errno` shows the variable of the C library.
Locals that have not run yet show arbitrary values. The adapter below knows
every mapping, hides those locals and shows typed values.

From a checkout on Linux, use Clang and a Python-enabled GDB. Keep the
executable and its matching `module.ir.json` together in the build directory.
Load the adapter explicitly from a trusted checkout.

```sh
./crank build examples/buffers.crk --target native -o out
gdb -nx -iex 'set debuginfod enabled off' -x tools/crank-gdb.py out/program
```

Set a breakpoint on the loop in [buffers.crk](../../examples/buffers.crk).
Start the program once, then step over the loop and examine the caller.

```text
(gdb) set may-call-functions off
(gdb) break buffers.crk:15
(gdb) run
(gdb) crank-bt
#0 total at buffers.crk:15
#1 consume at buffers.crk:20
#2 calculation at buffers.crk:29
#3 main at buffers.crk:36
(gdb) crank-print values.len
usize = 4
(gdb) next
(gdb) crank-print sum
f64 = 16.5
(gdb) frame 1
(gdb) crank-print values
Buffer(f64) = { len: 4, capacity: 4 }
```

The adapter also changes what GDB's own commands show. `backtrace`,
`print`, `info locals` and editors that use GDB receive source names, active
variants, text and the first 16 elements of a view, buffer or array.

```text
(gdb) crank-locals
held = { items: [40, 0], name: "edge", live: true }
step = 2
(gdb) print held->f_name
$1 = "edge"
(gdb) backtrace 1
#0  look (held={ items: [40, 0], name: "edge", live: true }, step=2) at main.crk:10
```

`crank-locals` lists the bindings that have run in the selected frame. A
field in a `print` expression carries its C name, `held->f_name`.
`crank-print held.name` takes the source path. `print/r` shows the C value.

Use `step` to enter calls, `finish` to return and `continue` to resume.
GDB's stop messages and breakpoints on functions use C symbols. A step can
enter a runtime helper. Use `crank-bt` to find the original GDB frame numbers for Crank
functions on the selected thread. Imported functions include their module
name, for example `dep::pick`.

`crank-print` accepts a parameter, a local or a dotted field path in the
selected frame. It reads stopped values without evaluating C expressions,
calling guest functions, resuming execution or granting capabilities.
GDB itself has the authority of the account running it. See
[typed inspection](debug-inspection.md) for supported values.

## Limits

- Use hosted debug builds with trap reports. Release builds and emitted C
  lack this mapping. The adapter has been exercised on Linux ELF. LLDB
  should show the plain names too, but no test runs it, and it has no adapter.
- Stop on a separate line after initialization. The adapter checks lexical
  visibility and hides locals on their declaration line. Avoid inspecting a
  local while stepping through its multiline initializer. Debug locations
  track physical storage, which can survive a move or a last-use drop.
  An owner is empty after its last use, and a view of it can show stale data.
- The compiler records parameters, ordinary bindings and destructuring.
  Some pattern captures and compiler-generated bindings have no mapping.
  Unavailable storage, including parallel spawn slots that might still be
  uninitialized, shows as `<optimized out>`. Unsupported representations
  show as `<opaque>`. `crank-print` shows the sizes of a buffer and never reads
  the allocation. `print`, `backtrace` and `crank-locals` do read it.
