# Windows target: core:dir and a target in the checker

Status: **proposal; step 1 of "Order" is built** (`--target windows-msvc`, E208
for `core:dir`, `HOST_MODULE_PLATFORMS` in `crank_lang/frontend/target_files.py`). Written 2026-12-16 on branch
`fix/msvc-emitted-c`. The Win32 mapping below is a plan from the API
documentation; none of it has been compiled or run on Windows.

## Where it stands

The emitted C compiles its runtime under MSVC through the guarded block at the
top of `runtime/c/c_runtime.h` (checked only with GCC standing in for MSVC,
`tests/test_msvc_emitted_c.py`). Files use `<io.h>`. A program that calls
`core:dir` still stops at `#error` in `runtime/c/c_dir_runtime.h`, at C
compile time, long after `crank check` accepted it.

Two things are missing: an implementation, and a way for the checker to say
"this target has no `core:dir`" before any C exists.

## What core:dir promises

`c_dir_runtime.h` walks a path one name at a time from a directory handle,
follows no symbolic link, and acts on the last name inside the open folder that
holds it, so a call stays beneath the directory it starts from. It rests on
`openat`, `fstatat`, `mkdirat`, `unlinkat`, `renameat`, `fdopendir` and
`fchmod`. The six host calls are `dir_open`, `dir_list`, `dir_create`,
`dir_change`, `dir_rename` and `dir_mode` (HOST-ABI.md).

Win32 has no `openat`. `FindFirstFileW` on a joined path string would list a
directory, but it gives up the promise: between the check of one name and the
use of the next, a name can become a link.

## Proposed mapping

Keep the walk; replace what each step calls. The handle-relative form on
Windows is the native call `NtCreateFile` with `RootDirectory` set to the
handle of the folder. It takes one name, and
`FILE_OPEN_REPARSE_POINT` makes it open a link itself instead of its target.

| POSIX today | Windows |
|---|---|
| directory handle (`int`) | `HANDLE` kept in a small table, so the Crank side keeps its `i32` |
| `openat(dir, name, O_NOFOLLOW)` | `NtCreateFile`, `RootDirectory = dir`, `FILE_OPEN_REPARSE_POINT` |
| `fstatat` for the kind, link check | `GetFileInformationByHandleEx(FileAttributeTagInfo)`: `FILE_ATTRIBUTE_REPARSE_POINT` is the link, reported as `UNI_FILE_LINK` |
| `mkdirat` | `NtCreateFile` with `FILE_CREATE \| FILE_DIRECTORY_FILE` |
| `unlinkat` | open the name, then `SetFileInformationByHandle(FileDispositionInfo)` |
| `renameat` | open the source, then `SetFileInformationByHandle(FileRenameInfo)` with `RootDirectory` of the target folder |
| `fdopendir` / `readdir` | `GetFileInformationByHandleEx(FileIdBothDirectoryInfo)` on the folder handle |
| `fchmod`, `dir_mode` | only the read-only attribute exists; the other mode bits read as set and a change of them is a status, not a silent success |
| `AT_FDCWD` | a handle opened once on `.` |

Names cross as UTF-16: the walk already has each name as bytes, so it converts
one name at a time (`MultiByteToWideChar`, `CP_UTF8`, `MB_ERR_INVALID_CHARS`)
and an invalid name is `UNI_FILE_INVALID_PATH`. A name with `\\`, `:` or a
trailing dot or space is rejected the same way, since Win32 would reinterpret it.

`FindFirstFileW` stays out: it is the path-string interface the walk exists to
avoid.

Open questions:

- `NtCreateFile` is declared in `winternl.h` and exported by `ntdll`. It is
  documented, but less stable in name than Win32; the alternative is to accept
  the race and say so in HOST-ABI.md. Recommended: `NtCreateFile`.
- Deleting or renaming a file another process holds open fails on Windows
  where POSIX succeeds. That is a new status the POSIX hosts never return.
- A file descriptor from `core:file` is a CRT descriptor today (`_open`).
  A file opened through a directory handle would need `_open_osfhandle`.

## What a target in the checker needs

Today the checker does not know where the program will run: `--emit c` writes
one text for every C compiler, and the platform is chosen by `#if` inside it.
That is why the missing `core:dir` can only be an `#error`.

1. **A target value.** Operating system, architecture and C ABI are enough:
   `linux`, `macos`, `windows`, `wasi`, `wasm` (host imports),
   `freestanding`; the pointer width follows. A full triple is what the C
   compiler takes; the checker needs only the parts that change what is legal.
2. **Where it comes from.** `--target` on `check` and `build`; the default
   is the host for an executable, and the existing profiles (`freestanding`,
   Wasm) become targets instead of separate switches.
3. **What it gates.** Each `core:` module that needs the host declares the
   targets it supports, next to its host imports. Importing one outside that
   list is a check error at the `import`, with the module and the target in
   the message. This is the same shape as E721 for a freestanding unit.
4. **Emitted C for another build system.** `--emit c` without `--target`
   stays portable text and is checked against every target the modules it
   imports have in common; with `--target` it is checked against that one.
   The `#error` stays as the last line of defence for a C compiler the text
   was not checked for.
5. **Not in scope.** Conditional compilation in Crank source (a `when target`
   form). A program that needs different code per target is a later question;
   this proposal only makes the mismatch an error at check time.

## Order

1. Target value and `--target`, gating `core:dir` on Windows with a check
   error. Small, and it removes the late `#error` for every user at once.
2. The Windows `core:dir` runtime, on a machine that can run it.
3. Threads on Windows (`UNI_THREADS` is forced to 0 under MSVC today).
