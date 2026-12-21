# Native cross-link preflight

Run the following command at the repository root before a desktop host run.

```sh
python3 tools/checks/native_cross.py
```

Use a Python interpreter that can run Crank and put these executables on
`PATH` before starting the check.

- Clang with the Apple x86-64 and ARM64 targets, `llvm-ar`, `ld64.lld`
  and `llvm-readobj`. On installations with versioned tool names, add
  the LLVM and LLD bin directories to `PATH`.
- Zig with `zig cc` and `zig ar` support for both macOS and Windows GNU.
  Zig provides the cross-target headers and libraries. Its cache must be
  writable. A cold Windows build can take several minutes.
- On macOS, install the Apple command line developer tools for the
  native binding check. Use `SDKROOT` or the SDK selected by `xcrun`.

The Linux x86-64 check was exercised with LLVM 22 and Zig 0.17.1.
The command prints the selected Zig version and fails if a required
tool is missing. It installs nothing.

## Reading the result

The first stage runs the Mach-O object and archive tests, Darwin binding
tests and SDK library tests. The native Darwin client test skips off macOS.
The second stage emits C once each for [borrowed lookup](../../examples/borrowed-lookup.crk)
and [buffers](../../examples/buffers.crk), then uses Zig to link each
program for all four targets.

| Zig target | Expected executable |
| --- | --- |
| `aarch64-macos` | ARM64 Mach-O |
| `x86_64-macos` | x86-64 Mach-O |
| `aarch64-windows-gnu` | ARM64 PE32+ console |
| `x86_64-windows-gnu` | x86-64 PE32+ console |

Each of the eight `PASS` lines follows a successful link and independent
LLVM header inspection for the target CPU, width and executable kind.
The tool uses temporary build directories. A failed test, link, header
check or timeout gives a nonzero exit status.

The eight programs are never executed. Their headers establish that the
programs cross-link. Windows process handling, Darwin loader behavior and
runtime semantics still require [platform tests](ci.md) on the target hosts.
