# Child programs

[core.process](../../core/process.crk) runs another program of the host to its end
and captures what it writes. It is native only.

| Operation | Contract |
| --- | --- |
| `command(mut space, program) -> Error!Command` | A command that runs `program`, looked up on the `PATH` of the host when it names no folder. Its words live in `space`. |
| `add(mut command, argument) -> Error!void` | Add one argument. An argument with a zero byte fails with `Failed`. A failed addition leaves the previous argument list intact. |
| `run(host.process, command, mut output, mut errors) -> Error!i32` | Start the program, wait for it to end, append what it wrote to stdout to `output` and what it wrote to stderr to `errors`, and return its exit status. A program ended by signal `n` gives `128 + n`. |

`output` and `errors` are `ByteBuilder`s of the caller, so the captured bytes stay in
the caller's allocator. The child inherits standard input, the environment and the
working directory. Its stdout and stderr go to unlinked temporary files in `TMPDIR`
(or `/tmp`) that are read back after it ends, so a child that writes much to both
never stalls on a full pipe. If the selected directory is unusable or either
capture cannot be prepared, `run` returns `Failed` without starting the child.

## Errors

`process.Error` includes `mem.Error` for the builders and the command, and adds:

| Variant | When |
| --- | --- |
| `NotFound` | no program of that name, also on the `PATH` |
| `PermissionDenied` | the host refused to start it, or the token lacks the right |
| `Failed` | it could not be started, waited for or read, or an argument holds a zero byte |

## Authority

`run` takes `ref host.ProcessAccess`, the `process` leaf of the `Host`
(`host.take_process(move host)` takes it out). A library that reaches `run` needs
the permission `process` in `[permissions]` of `crank.toml`; without it the build
fails with E410 (SPEC.md, "Permissions").

## Targets

The interpreter and native builds run the program (`posix_spawnp`). Wasm and WASI
start no other program: a Wasm build of a program that imports `core:process`, on
either Wasm backend, is **E209** at that import.

## Example

```crk test no-run
import "core:byte_builder"
import "core:process"

error Error { include process.Error }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "git")
    try process.add(mut command, "status")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let status = try process.run(host.process, command, mut output, mut errors)
    print(status, byte_builder.len(mut output))
}
```

## Windows work in progress

The [private argument encoder](../../runtime/c/c_process_windows_args.h)
converts a NUL-separated UTF-8 command to UTF-16 in caller storage. It rejects
malformed sequences, surrogate code points and out-of-range values. It keeps
the program name separate from the [Microsoft C runtime argument quoting
rules](https://learn.microsoft.com/en-us/cpp/c-language/parsing-c-command-line-arguments),
preserves empty arguments and rejects a line exceeding the
[CreateProcessW limit](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-createprocessw)
of 32,767 UTF-16 units including the terminator.

This experiment assumes a child using Microsoft CRT parsing. It performs
no shell expansion. A [private launcher](../../runtime/c/c_process_windows_spawn.h)
borrows three stream handles and passes only inheritable duplicates through
the [Windows handle list](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute).
It requires a caller that has checked the process right and resolved an absolute
executable path. The caller owns the returned process handle and the captures.

The [private capture probe](../../runtime/c/c_process_windows_capture.h)
uses a pair of anonymous pipes. Each turn drains up to 4096 bytes per stream
even after the caller's buffers fill. The probe retains each prefix and flags
truncation independently. After the direct child exits it drains a snapshot of
the remaining bytes, so it need not wait for descendants to close inherited
writers. The raw Windows exit code is separate from launch and I/O errors.

The wait budget starts after launch. A timeout or I/O failure closes the pipes
and returns any unfinished process handle for the caller to manage and close.
The child may still be running. Replaying the command could repeat effects.

Windows execution still needs executable lookup, public exit status and
truncation rules, and coordination with concurrent launches that inherit
all handles. The public `process.run` path does not use this experiment.
