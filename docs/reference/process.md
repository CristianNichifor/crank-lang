# Child programs

[core.process](../../core/process.crk) runs another program of the host to its end
and captures what it writes. It supports the interpreter and POSIX native builds.

| Operation | Contract |
| --- | --- |
| `command(mut space, program) -> Error!Command` | A command that runs `program`, looked up on the `PATH` of the host when it names no folder. Its words live in `space`. |
| `add(mut command, argument) -> Error!void` | Add one argument. An argument with a zero byte fails with `Failed`. A failed addition leaves the previous argument list intact. |
| `run(host.process, command, mut output, mut errors) -> Error!i32` | Start the program, wait for it to end, append what it wrote to stdout to `output` and what it wrote to stderr to `errors`, and return its exit status. A program ended by signal `n` gives `128 + n`. |

`output` and `errors` are `ByteBuilder`s of the caller, so the captured bytes stay in
the caller's allocator. The child inherits standard input, the environment and the
working directory. Its stdout and stderr go to temporary files in `TMPDIR`
that are read back after it ends. Without `TMPDIR`, POSIX uses `/tmp` and the
Windows interpreter uses Python's temporary directory. A child that writes much to both
never stalls on a full pipe. If the selected directory is unusable or either
capture cannot be prepared, `run` returns `Failed` without starting the child.

## Errors

`process.Error` includes `mem.Error` for the builders and the command, and adds:

| Variant | When |
| --- | --- |
| `NotFound` | no program of that name, also on the `PATH` |
| `PermissionDenied` | the host refused to start it, or the token lacks the right |
| `Failed` | the program could not be started or waited for, a capture read or close failed, or an argument holds a zero byte |

`run` attempts to close both captures even on error. A read or allocation
failure takes precedence over a close error. Bytes already appended stay in
the builders, and the child may already have run.

## Authority

`run` takes `ref host.ProcessAccess`, the `process` leaf of the `Host`
(`host.take_process(move host)` takes it out). A library that reaches `run` needs
the permission `process` in `[permissions]` of `crank.toml`; without it the build
fails with E410 (SPEC.md, "Permissions").

## Targets

The interpreter runs children on POSIX and Windows. Native builds support
POSIX. An explicit `--target windows-msvc` rejects the import with **E208**.
Wasm and WASI cannot start child programs. Both Wasm backends report
**E209** at the import of `core:process`.

## Windows interpreter

Program names and arguments must be valid UTF-8. Use a `.exe` file or omit
the extension. For a bare name the interpreter searches nonempty `PATH`
entries in order. To run a file in the current directory, give an explicit
relative path such as `.\tool.exe`. The interpreter passes the absolute
executable path to Windows and uses Microsoft C runtime argument quoting.
It does not invoke a shell or accept batch files.

A malformed argument or unsupported executable name returns `Failed`.
An exit code above 2,147,483,647 also returns `Failed` after the child has
run. Such a status cannot fit a nonnegative `i32`. The builders remain
unchanged in this case.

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

## Windows native work in progress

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
truncation independently. After the direct child exits, the probe checks the
available byte count on both pipes before draining either one. Each final read
stays within that stream's snapshot even if descendants keep writing. A final
read failure on one pipe still allows the other to drain. The probe reports the
first error separately from the raw Windows exit code.

The caller may lend a manual-reset cancellation event. It stays open and
must not be reset during capture. The probe checks it before pipe setup and
again before launch. Once launched, each wait observes both child completion
and cancellation. If both are signalled together, completion wins and the
probe drains the final snapshot. The wait budget starts after launch.

A timeout, cancellation or I/O failure closes the pipes and returns any
unfinished child handle to the caller. Replaying the command could repeat
effects. The caller can wait again with a finite budget or explicitly request
termination of the direct child. [Termination is asynchronous](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-terminateprocess).
The reap helper closes the handle after observing exit and reading the code.
If reading the exit code or closing the process handle fails during capture,
the caller receives the handle for a retry. If reaping fails or times out,
the caller retains ownership for another attempt. The capture error stays
separate from the cleanup result.

An internal `CBackend(..., experimental_windows_process=True)` option
connects the argument encoder and launcher to the ordinary
[`process.run` host calls](../../runtime/c/c_process_windows_runtime.h).
The private native `build` and `CEmissionSession.build` paths accept the
same option for hosted programs, including threaded builds. When a program
uses the launcher, the native cache tracks the selected runtime and its
headers. Programs without process calls can reuse the same objects with
either setting.

The launcher uses the existing
process permission, selects an explicit executable from the given path or
nonempty `PATH` entries and rejects scripts. It creates two exclusive,
delete-on-close files. The child gets write-only duplicates for stdout
and stderr. The parent returns rewound binary descriptors for the
existing builder drains. It waits for the child without a timeout and
rejects exit codes above 2,147,483,647. Bounded pipe capture and cancellation
remain separate experiments.

The switch does not change `--target windows-msvc` or the public CLI.
Native activation still needs Windows execution evidence and coordination
with concurrent launches that inherit all handles. The Windows interpreter
uses Python's subprocess support independently.
