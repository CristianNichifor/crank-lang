# Step through a Wasm program

Run from the repository root with Python, Node and `llvm-dwarfdump` on
`PATH`. The adapter uses Node's in-process inspector and the DWARF 4 text
dump. The examples below were tested with Node 24 and LLVM 22 on Linux.
Keep `module.wasm`, `module.json` and `module.ir.json` together from
one local debug build. Use trusted builds only.

Try [the callback example](../../examples/function-values.crk) on Clang Wasm.

```sh
./crank build examples/function-values.crk --target wasm -o outputs/debug-clang
python3 -m tools.wasm_debug outputs/debug-clang -b function-values.crk:20
```

For Direct Wasm, include the optional debug sections.

```sh
./crank build examples/function-values.crk --target wasm --wasm-backend direct --dwarf -o outputs/debug-direct
python3 -m tools.wasm_debug outputs/debug-direct -b function-values.crk:20
```

At the first stop type `bt`. The caller of `apply_twice` is `main` on
line 31. Type `print x` to see `x i32 = 3`. Type `step` to enter `double`
on line 8. Use `quit` to stop there.

| Command | Effect |
| --- | --- |
| `bt` | List Crank frames, including mapped inline calls. |
| `frame 1` | Select the caller for inspection. Frame 0 is the innermost call. |
| `locals` | Print named bindings in the selected frame. |
| `print x` or `print box.count` | Read a name or field path without calling the guest. |
| `step` | Stop at the next mapped statement, including calls. |
| `next` | Skip deeper frames unless a breakpoint is hit. |
| `continue` | Resume until a breakpoint or exit. |
| `quit` | Terminate the guest. End of command input does the same at a stop. |

Repeat `-b FILE:LINE` for several stops. Use the full path if file names
collide. Omit all breakpoints to stop on the first mapped statement.
One process runs the entry point once. The guest prints to standard
output and debugger messages go to standard error. Commands can come
from a pipe. The adapter allows only the `env.write`, `env.number` and
`env.integer` print imports. It rejects other imports before instantiation,
including clocks, guest input and file, network and random access.

## Limits

Stepping follows emitted statement rows. The compiler can combine lines
or emit multiple stops on a loop line. Use a separate line per binding
and inspect after its declaration. The debugger installs a stop at every
statement, so use small fixtures. Release builds, worker threads and WASI
are outside this workflow.

Clang Wasm uses compiler binding names and DWARF frame offsets, including
record members. Direct Wasm reads scalar parameters and top-level locals
from live Wasm local slots. Nested bindings and composite Direct Wasm
locations are unsupported. A missing or unsupported location displays
`<optimized out>`. An opaque value has storage but no supported display.

Direct Wasm emits more location information than this adapter displays.
A `defer` registration preserves verified local locations, including
locals inside an `if` arm and scalars stored in the function's frame.
The deferred call runs at block exit. A mismatched store or an unverified
frame initializer can still leave a variable without a location.
Inspect the emitted ranges with `llvm-dwarfdump --debug-info --debug-loc`
on the module.

The adapter accepts names and field paths only. It never evaluates
expressions in the JavaScript or Wasm runtime.
