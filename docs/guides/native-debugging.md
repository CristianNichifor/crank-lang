# Inspect a native Crank program with GDB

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

Use `step` to enter calls, `finish` to return and `continue` to resume.
GDB's ordinary stop messages use C symbols. A step can enter a runtime
helper. Use `crank-bt` to find the original GDB frame numbers for Crank
functions on the selected thread. Imported functions include their module
name, for example `dep::pick`.

`crank-print` accepts a parameter, a local or a dotted field path in the
selected frame. It reads stopped values without evaluating C expressions,
calling guest functions, resuming execution or granting capabilities.
GDB itself has the authority of the account running it. See
[typed inspection](debug-inspection.md) for supported values.

## Limits

- Use hosted debug builds with trap reports. Release builds and emitted C
  lack this mapping. The adapter has been exercised on Linux ELF.
- Stop on a separate line after initialization. The adapter checks lexical
  visibility and hides locals on their declaration line. Avoid inspecting a
  local while stepping through its multiline initializer. Debug locations
  track physical storage, which can survive a move or a last-use drop.
- The compiler records parameters, ordinary bindings and destructuring.
  Some pattern captures and compiler-generated bindings have no mapping.
  Unavailable storage, including parallel spawn slots that might still be
  uninitialized, shows as `<optimized out>`. Unsupported representations
  show as `<opaque>`. Buffer inspection shows sizes and never reads the
  allocation contents.
