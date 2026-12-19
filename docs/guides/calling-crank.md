# Calling Crank from C, Rust, Zig, Go and Python

A Crank library becomes one C file, one header and no runtime to install. The
build system you have compiles it. Every recipe below is a test: `tests/test_recipes.py`
takes the files and commands from this page, builds them and runs the program,
where the tool is installed.

## What the compiler writes

| Command | Files | Needs |
| --- | --- | --- |
| `crank build lib.crk --emit c --release -o out` | `module.c`, `module.h`, `module.hpp`, `module.d` | no C compiler |
| `crank build lib.crk --native-artifact static --release -o out` | `libmodule.a`, `module.h`, `module.hpp`, `module.d` and the reports of a build | Clang |

- **`module.c` is C11 for GCC 13 or newer and for Clang**, with the GNU extensions that
  both accept under `-std=c11`. It needs no other file and no Crank library. Other
  compilers, MSVC among them, are not supported.
- **Compile it with `-std=c11`, never with `-ffast-math`.** In its default GNU mode GCC
  may fuse `a * b + c` into one instruction, and floats then differ from the other
  backends. If you need `-std=gnu11`, add `-ffp-contract=off`.
- **The exports in `module.h` are the interface.** `export extern "C" fn adler` is
  the C function `adler`. Every other name, the layout of the text and the runtime inside it may change with each
  compiler version: do not call them and do not patch the file.
- **`module.hpp` is the same interface for C++23**, written beside `module.h` when the library has
  exports. It includes `module.h` and adds a namespace named after the library: a slice is a
  `std::span`, an export that can fail returns `std::expected` with an `enum class`, and the size,
  alignment and field offsets of each record are checked with `static_assert`. Each declaration names
  its `.crk` line in a comment; `module.h` holds no line numbers, so it changes only when the interface does.
  An older standard is refused with `#error`. If an export or record has the name of the library, the
  namespace gets a trailing underscore.
- On macOS, the install name of a shared library is the absolute path of the
  published `module.so`. This lets one host link two libraries from different
  folders without extra run paths. Build each library in its final location
  before linking the host. Moving the output folder changes the install name
  and therefore the library bytes. Temporary staging folders do not affect it.
- **`module_ctypes.py` is the same interface for Python**, written beside `module.so` by a native build
  of a library with exports; `--emit c` does not write it, since it has no library to load. It needs only
  the standard library: put its folder on `sys.path` and `import module_ctypes`.
  - A record is a `ctypes.Structure`. The binding checks its size, alignment and field offsets
    at import, including under `python -O` and `python -OO`. A mismatch raises `ImportError`
    with the actual and expected values.
    A pointer field is a `ctypes.POINTER` of its type and a C function field a `ctypes.CFUNCTYPE`.
    A returned record containing pointers or callbacks keeps the call's slice storage and
    pointer-bearing record arguments alive. This also covers a previous result passed through
    an iterator or a `memoryview` as a read-only record slice. Keep the result alive while using
    its fields. Copying raw bytes or assigning an address yourself leaves you responsible for
    keeping the pointee or callback alive.
  - A slice takes `bytes`, a `bytearray`, a `memoryview`, a ctypes array or a sequence of values. A
    `mut` slice is written in place, so it needs a writable, C-contiguous buffer.
    Read-only or strided buffers raise `TypeError`. Typed buffers passed to a `mut` slice and
    typed memoryviews must match the native element representation, including width, sign
    and byte order. For example, `array("l")` stores C longs, so use it with `i32` on Windows
    and `i64` on 64-bit Linux and macOS. Mismatches raise `TypeError`. To pass raw bytes
    explicitly, use a byte buffer or `memoryview(data).cast("B")`.
    The start of a nonempty buffer
    passed directly to C must be aligned for the element type or the binding raises
    `ValueError`. For example, a one-byte offset into a bytearray can misalign an
    `i32` slice. The binding also raises `ValueError` before the call if two nonempty byte ranges
    passed to C overlap and at least one belongs to a `mut` slice.
  - An export that can fail returns its value or raises the class of its error enum, a subclass of
    `CrankError` with `code`, `name` and the message as its text.
  - `on_trap(hook)` gives the report of a failed check to `hook` as text before the process ends;
    `on_trap(None)` restores stderr.
  - C keeps types, enums and functions apart and a Python module does not: two of them with one name
    fail the build with a message that names both. One with a name of the binding itself, such as
    `ctypes`, or a Python keyword gets a trailing underscore: `ctypes_`.
- Only the exports are global symbols, so two modules link into one program when
  their exports have different names. Two Crank libraries in one program need
  different library names, set with `--library-name`.
- `module.d` is a make dependency file, as `cc -MMD -MP` writes it. It names every
  `.crk` file read, those of `core:` included, and the `crank.toml`. Its targets are
  spelled as `-o` spelled the directory.
- With `--release` the text names `.crk` files from the directory of the root file and holds no path of your machine, so you can commit `module.c`
  and `module.h`, and others build the project without Crank.
- A trap (overflow, index out of range) ends the process, after a line
  `file:line:col: error[CODE]: message` on stderr. A program that has its own log takes
  that line with `checksum_on_trap`, named after the library. The process still ends, and
  text still buffered in `stdout` may be lost: flush it in the hook if you need it.

  ```text
  static void log_trap(const char *report) { syslog(LOG_CRIT, "%s", report); }
  checksum_on_trap(log_trap);  // once, at the start; any thread may call log_trap
  ```

- A program that imports C functions leaves them undefined. The build that links the
  program names the objects and libraries.

## The library

All recipes use this file. It computes an Adler-32 checksum. C sees the slice as a
pointer and a count: `uint32_t adler(const uint8_t *data, size_t data_len);`.

**`checksum.crk`**

```crk test
export extern "C" fn adler(data: []u8) -> u32 {
    mut low: u32 = 1
    mut high: u32 = 0
    for byte in data {
        low = (low + (byte as u32)) % 65521
        high = (high + low) % 65521
    }
    return high * 65536 + low
}
```

Every program below prints `11e60398`, the checksum of `Wikipedia`.

## make

**`main.c`**

```c
#include "module.h"
#include <stdio.h>
#include <string.h>

int main(void) {
    const char *text = "Wikipedia";
    printf("%08x\n", (unsigned)adler((const uint8_t *)text, strlen(text)));
}
```

**`Makefile`**

```make
CFLAGS = -std=c11 -O2 -Iout

app: main.o out/module.o
	$(CC) $^ -lm -o $@

main.o: out/module.h
out/module.h: out/module.c
out/module.c: checksum.crk
	crank build checksum.crk --emit c --release -o out

-include out/module.d
```

```sh
make
./app
```

## C++23

**`main.cpp`**

```cpp
#include "module.hpp"
#include <cstdio>
#include <string_view>

int main() {
    std::string_view text = "Wikipedia";
    auto bytes = std::span(reinterpret_cast<const uint8_t *>(text.data()), text.size());
    std::printf("%08x\n", static_cast<unsigned>(checksum::adler(bytes)));
}
```

```sh
crank build checksum.crk --emit c --release -o out
cc -std=c11 -O2 -c out/module.c -o module.o
clang++ -std=c++23 -O2 -Iout main.cpp module.o -lm -o app
./app
```

## CMake

`main.c` is the file above. `DEPFILE` needs CMake 3.20 for Makefiles and any version
for Ninja.

**`CMakeLists.txt`**

```cmake
cmake_minimum_required(VERSION 3.20)
project(app C)
set(out ${CMAKE_CURRENT_BINARY_DIR}/checksum)
add_custom_command(
  OUTPUT ${out}/module.c ${out}/module.h
  COMMAND crank build ${CMAKE_CURRENT_SOURCE_DIR}/checksum.crk --emit c --release -o ${out}
  DEPENDS checksum.crk
  DEPFILE ${out}/module.d)
add_executable(app main.c ${out}/module.c ${out}/module.h)
target_include_directories(app PRIVATE ${out})
target_compile_options(app PRIVATE -std=c11)
target_link_libraries(app PRIVATE m)
```

```sh
cmake -S . -B build
cmake --build build
./build/app
```

## Cargo

The static library needs no crate. With the `cc` crate you can compile `module.c`
from `--emit c` instead, and then Clang is not needed.

**`Cargo.toml`**

```toml
[package]
name = "app"
version = "0.1.0"
edition = "2021"
```

**`build.rs`**

```rust
use std::{env, fs, process::Command};

fn main() {
    let out = env::var("OUT_DIR").unwrap();
    let built = Command::new("crank")
        .args(["build", "checksum.crk", "--native-artifact", "static", "--release", "-o", &out])
        .status()
        .expect("crank is not on PATH");
    assert!(built.success());
    println!("cargo:rustc-link-search=native={out}");
    println!("cargo:rustc-link-lib=static=module");
    println!("cargo:rustc-link-lib=m");
    // module.d gives each file that the compiler read an empty rule, "file:".
    let rules = fs::read_to_string(format!("{out}/module.d")).unwrap();
    for file in rules.lines().filter_map(|line| line.strip_suffix(':')) {
        println!("cargo:rerun-if-changed={}", file.replace("\\ ", " "));
    }
}
```

**`src/main.rs`**

```rust
extern "C" {
    fn adler(data: *const u8, data_len: usize) -> u32;
}

fn main() {
    let data = b"Wikipedia";
    // Sound: the prototype is the one in module.h, and the function only borrows the bytes.
    let sum = unsafe { adler(data.as_ptr(), data.len()) };
    println!("{sum:08x}");
}
```

```sh
cargo run --quiet --offline
```

## zig build

Checked with Zig 0.17; the build API changes between versions.

**`build.zig`**

```zig
const std = @import("std");

pub fn build(b: *std.Build) void {
    const crank = b.addSystemCommand(&.{ "crank", "build" });
    crank.addFileArg(b.path("checksum.crk"));
    crank.addArgs(&.{ "--emit", "c", "--release", "-o" });
    const out = crank.addOutputDirectoryArg("checksum");

    const module = b.createModule(.{
        .root_source_file = b.path("main.zig"),
        .target = b.graph.host,
        .optimize = .ReleaseSafe,
        .link_libc = true,
    });
    module.addCSourceFile(.{ .file = out.path(b, "module.c"), .flags = &.{"-std=c11"} });
    b.installArtifact(b.addExecutable(.{ .name = "app", .root_module = module }));
}
```

**`main.zig`**

```zig
const std = @import("std");

extern fn adler(data: [*]const u8, data_len: usize) u32;
extern fn printf(format: [*:0]const u8, ...) c_int;

pub fn main() void {
    const data = "Wikipedia";
    _ = printf("%08x\n", adler(data, data.len));
}
```

```sh
zig build
./zig-out/bin/app
```

A change in a file that `checksum.crk` imports is seen only when it is listed too:
`crank.addFileInput(b.path("other.crk"))`.

## Go with cgo

cgo compiles every C file of the package, so `module.c` lives beside the Go code.

**`go.mod`**

```text
module app

go 1.21
```

**`main.go`**

```go
package main

//go:generate crank build checksum.crk --emit c --release -o .

// #cgo CFLAGS: -std=c11
// #cgo LDFLAGS: -lm
// #include "module.h"
import "C"
import (
	"fmt"
	"unsafe"
)

func main() {
	data := []byte("Wikipedia")
	sum := C.adler((*C.uint8_t)(unsafe.Pointer(&data[0])), C.size_t(len(data)))
	fmt.Printf("%08x\n", uint32(sum))
}
```

```sh
go generate
go build -o app
./app
```

Commit `module.c` and `module.h` when the package is meant for `go get`: it runs no
generator.

## Python wheel

A wheel is a zip file with the package and three metadata files. The library does
not use the Python C API, so one wheel serves every Python 3 of a platform.

**`checksum/__init__.py`**

```python
import ctypes
from pathlib import Path

_library = ctypes.CDLL(str(Path(__file__).with_name("module.so")))
_library.adler.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
_library.adler.restype = ctypes.c_uint32


def adler(data: bytes) -> int:
    return _library.adler(data, len(data))
```

**`make_wheel.py`**

```python
import base64
import hashlib
import sysconfig
import zipfile

platform = sysconfig.get_platform().replace("-", "_").replace(".", "_")
tag, info = f"py3-none-{platform}", "checksum-0.1.0.dist-info"
files = {name: open(name, "rb").read() for name in ("checksum/__init__.py", "checksum/module.so")}
files[f"{info}/METADATA"] = b"Metadata-Version: 2.1\nName: checksum\nVersion: 0.1.0\n"
files[f"{info}/WHEEL"] = f"Wheel-Version: 1.0\nGenerator: make_wheel\nRoot-Is-Purelib: false\nTag: {tag}\n".encode()
record = ""
for name, data in files.items():
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    record += f"{name},sha256={digest},{len(data)}\n"
files[f"{info}/RECORD"] = (record + f"{info}/RECORD,,\n").encode()
with zipfile.ZipFile(f"checksum-0.1.0-{tag}.whl", "w", zipfile.ZIP_DEFLATED) as wheel:
    for name, data in files.items(): wheel.writestr(name, data)
```

```sh
crank build checksum.crk --emit c --release -o out
cc -std=c11 -O2 -fPIC -shared out/module.c -lm -o checksum/module.so
python3 make_wheel.py
python3 -m pip install --quiet --no-index --no-deps --target site checksum-0.1.0-*.whl
cd site && python3 -c 'import checksum; print("%08x" % checksum.adler(b"Wikipedia"))'
```

`linux_x86_64` is a tag for your own machines. PyPI takes `manylinux` tags: build in
such an image and run `auditwheel repair`.
