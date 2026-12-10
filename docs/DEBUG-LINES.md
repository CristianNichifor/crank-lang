# Debug line mapping

Debug builds (`uni.py build` without `--release`) map emitted C back to
`.uni` source lines with `#line` directives in `module.c` and in every
native unit compiled from it. gdb/lldb breakpoints, backtraces,
`llvm-symbolizer`/`addr2line` and sanitizer reports then name the `.uni`
file and line. Clang Wasm is compiled from the same `module.c` with `-g`, so
its DWARF line table names the `.uni` file too.

Release builds (`--release`) emit no directive: `module.c`, `program`,
`module.so` and `module.wasm` are byte-identical to builds without this
feature. Direct Wasm emits no DWARF and is unchanged.

## How it works

`CBackend.debug_lines` is set by `backend.build` when `optimize` is false.
`CBackend.source_line(node)` records `#line <line> "<token.file>"` for each
function and each statement; `CBackend.line()` writes that directive before
every C line it emits. A directive numbers only the line after it, so one
directive per statement would let a call on the statement's third C line report
the `.uni` line + 2. Nested statements restore the enclosing statement's
directive when they finish, so closing braces and cleanup belong to the
enclosing statement. The directive flag is part of the emission-reuse
environment, so cached function bodies never mix debug and release text.

## Evidence

Program: `tests/test_debug_lines.py` (`PROGRAM`), indexing past a
`[3]i32` on line 5, called from lines 10 and 11.

```
python3 uni.py build trap.uni -o dbgbuild --target both
gdb -batch -ex "break trap.uni:5" -ex run -ex bt dbgbuild/program
  Breakpoint 1, u_function_0 (arg_values=..., arg_index=0) at .../trap.uni:5
  5	    return values[doubled]
  #0  u_function_0 (arg_values=..., arg_index=0) at .../trap.uni:5
  #1  0x0000555555555214 in u_function_1 () at .../trap.uni:10

gdb -batch -ex run -ex bt dbgbuild/program      # second call traps
  Program received signal SIGILL, Illegal instruction.
  #0  uni_trap () at .../dbgbuild/<runtime>.h:124
  #1  uni_index (index=4, length=3) at .../dbgbuild/<runtime>.h:302
  #2  u_function_0 (arg_values=..., arg_index=2) at .../trap.uni:5
  #3  u_function_1 () at .../trap.uni:11

llvm-symbolizer --obj=dbgbuild/program 0x13fc 0x12e5
  u_function_0  .../trap.uni:5:21
  u_function_1  .../trap.uni:11:22

llvm-dwarfdump --debug-line dbgbuild/module.wasm   # file name "trap.uni", rows on lines 3-11
```

`tests/test_debug_lines.py` checks release has no directive, each C line of
a statement has its own directive, and `llvm-symbolizer` maps both call sites
to `.uni` lines 10 and 11.

## Limits

- Runtime helpers (`uni_trap`, `uni_index`, ...) still resolve to the
  generated runtime header; the first `.uni` frame is the caller.
- Paths are the token's file name as given to `uni.py`; a relative path is
  resolved against the compilation directory.
- Session-native builds (`_build_emitted_native`, semantic-session reuse)
  receive already emitted C and do not add directives yet.
