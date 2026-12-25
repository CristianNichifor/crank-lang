# Inspect a stopped Crank value

In a [native debugging session](native-debugging.md), select the frame
with GDB's `frame N` and use `crank-print`. At a Crank Wasm debugger
prompt, use `frame N` and `print`. Both accept a local or parameter name
followed by zero or more dotted fields. Stop after the binding has run.

For example, the [inspection test](../../tests/test_debug_inspect.py)
stops before the final print in `main`. These commands inspect that same
stop without advancing the program.

```text
(gdb) crank-print point.x
i32 = 7
(gdb) crank-print item
Option(Point) = Some({ x: 7, good: true })
(gdb) crank-print err
Bad = Lost
(gdb) crank-print data
Buffer(i32) = { len: 0, capacity: 5 }
(gdb) crank-print cancel
task.Cancel = running
```

- Records show their fields. Enums and options show only the active
  variant, including options stored in an ID word. An error result shows
  its successful value or the error enum and variant.
- For a buffer, slab or byte builder, inspect `.len` or `.capacity` in
  elements. Slices and strings expose length. The inspector does not
  follow backing pointers, list heap contents or expose allocator tokens.
  In GDB, `crank-locals` and `print` do show text and the first elements.
- A task executor shows its mode. A cancellation token shows the stored
  state. `deadline armed` means the token carries a deadline. Checking
  whether it has elapsed would require reading a clock. A sequential
  handle can show its stored result when the compiler exposes it.
- A missing storage location shows as `<optimized out>`, including a
  parallel result slot that may still be uninitialized. An unsupported
  representation such as a host capability shows as `<opaque>`. Available
  values depend on the backend's debug information. Large records can
  end in `...`. Inspect a smaller field directly to see more detail.

The inspector rejects calls, assignments, arithmetic, indexing and pointer
expressions before looking up any binding. It uses compiler type information
and reads the selected frame without invoking guest functions, requesting
host permissions or resuming tasks. This applies to the Crank inspection
commands. Running a program or issuing other GDB commands can have effects.
