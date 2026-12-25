# Child programs

[core.process](../../core/process.crk) runs another program of the host to its end
and captures what it writes. The interpreter and hosted native builds support POSIX and Windows.

| Operation | Contract |
| --- | --- |
| `command(mut space, program) -> Error!Command` | A command that runs `program`, looked up on the `PATH` of the host when it names no folder. Its words live in `space`. |
| `add(mut command, argument) -> Error!void` | Add one argument. An argument with a zero byte fails with `ProcessFailed`. A failed addition leaves the previous argument list intact. |
| `run(host.process, command, mut output, mut errors) -> Error!i32` | Start the program, wait for it to end, append what it wrote to stdout to `output` and what it wrote to stderr to `errors`, and return its exit status. A POSIX program ended by signal `n` gives `128 + n`. |
| `run_inherit(host.process, command) -> Error!i32` | Start the program with the standard output and error of this one, wait for it to end and return its status as `run` does. Nothing is captured. |
| `run_limited(host.process, command, mut output, mut errors, limit) -> Error!Capture` | Run once and append up to `limit` bytes to each builder. The result holds `status: i32`, `stdout_truncated: bool` and `stderr_truncated: bool`. |
| `run_timeout(host.process, command, mut output, mut errors, limit, timeout_ms) -> WaitError!Capture` | Apply the same per-stream limit as `run_limited` and wait up to `timeout_ms: i32` milliseconds for the direct child. |
| `run_group_timeout(host.process, command, mut output, mut errors, limit, timeout_ms) -> WaitError!Capture` | On Linux start a new session and signal its initial process group on timeout. |

`output` and `errors` are `ByteBuilder`s of the caller, so the captured bytes stay in
the caller's allocator. The child inherits standard input and the working directory.
Use [`run_env_timeout`](environment.md) to pass only selected environment
entries. The operations in the table inherit the host environment. The host prepares two temporary files in `TMPDIR` before launch.
Without `TMPDIR`, POSIX uses `/tmp` and the Windows interpreter uses Python's
temporary directory. Windows native builds use the host temporary path from
`GetTempPathW`. If the selected directory is unusable or either capture cannot
be prepared, all operations return `ProcessFailed` without starting the child.

`run_inherit` captures nothing, so it prepares no files: what the child writes is seen
while it runs, in any amount. What the program itself wrote before the call comes first.
A library that calls it needs the rights `process`, `input` and `output`, since the child
reads and writes the streams of this program. A standard stream that Windows reports as absent is the null device for the child.

The `usize` limit applies separately to the new bytes from each stream. A
flag is true only when the child wrote more than the limit on that stream.
With a zero limit, the flags report which streams were nonempty. The caller
owns the builders and can reuse the command.

For commands that run side by side, see [below](#several-programs-at-once). For a pair of concurrent commands with caller-supplied input, see
[Linux process pipelines](process-pipelines.md).

## Several programs at once

`process.Children` owns running programs. One thread starts them and takes back whichever ends first.

| Operation | Contract |
| --- | --- |
| `children(mut space) -> Error!Children` | An owner without children. |
| `start(host.process, mut running, command, tag, limit) -> Error!void` | Start the program and return. `tag: usize` is a number of your own for it. `limit` bounds each stream as in `run_limited`. A program that cannot be started fails here and leaves the others alone. |
| `wait_any(mut running, mut output, mut errors) -> Error!option.Option(Ended)` | Sleep until a child has ended, append what it wrote and return its `tag`, `status`, `stdout_truncated` and `stderr_truncated`. If several have ended, the one started first comes first. `None` when no child runs. |
| `count(running) -> usize` | Children that were started and not yet returned by `wait_any`. |

```crk test no-run
import "core:byte_builder"
import "core:option"
import "core:process"

error Error { include process.Error }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut running = try process.children(mut heap)
    mut next: usize = 0
    while true {
        // Ten commands, at most four at a time.
        while next < 10 and process.count(running) < 4 {
            let command = try process.command(mut heap, "date")
            try process.start(host.process, mut running, command, next, 4096)
            next += 1
        }
        mut output = try byte_builder.new(mut heap)
        mut errors = try byte_builder.new(mut heap)
        match try process.wait_any(mut running, mut output, mut errors) {
            option.Option.None { break }
            option.Option.Some(ended) { print(ended.tag, ended.status, byte_builder.len(mut output)) }
        }
    }
}
```

- **The end of the owner.** When a `Children` is destroyed, also by `try` or `fail`, the host kills and reaps
  the direct children that still run. That is after its last use, so go on calling `wait_any` until it returns
  `None` if every command shall end by itself. Helpers that a child started may live on. A trap, or a signal that
  ends the program, runs no cleanup, and then the children live on too.
- **Standard input** of these children is empty. The environment and the working directory are inherited.
- **Output** is captured as described below. On Linux with a `limit` below the maximum `usize` the host reads the pipes
  only inside `wait_any`. A child that writes more than a pipe holds (64 KiB by default) pauses until the next
  call. It cannot block the program.
- **Errors.** When `wait_any` fails, the child that it is about has been reaped and is no longer counted, and its
  tag is lost. The others go on.
- **Rights.** Only `start` needs `host.process`. Nothing else can fill a `Children`.
- **Open files.** A child waiting for `wait_any` holds two files of the program, and two pipes on Linux. No child
  gets a file, pipe or socket of another one.
- **Waiting** asks each child in turn and sleeps in between for 1 to 16 ms. Output and most ends wake it earlier on
  Linux, and an end among the first 64 children on Windows.

`run`, `run_inherit` and the timed operations can be called while children run. Tasks do not help here: a task that starts a
program runs on its caller. `crank check` and `crank build` say so with the warning W300 when every task of a parallel scope
starts a program.

## Capture storage

On Linux, the interpreter and hosted native runtime use pipes for
`run_limited`, `run_timeout` and `run_group_timeout` when `limit` is below the maximum `usize`.
The child's stdout and stderr are then nonseekable. The host drains both
streams while waiting, reading up to 16 KiB per stream per turn even after
the prefixes fill. Each temporary file holds at most **limit + 1 bytes**.
The extra byte distinguishes an exact fit from truncation. This bound
covers file contents, excluding filesystem overhead, kernel pipe buffers,
fixed-size transfer buffers and the caller's builders.

After observing the direct child's exit, the host snapshots the pending byte
counts on both pipes and reads only as much of each snapshot as needed.
Descendants can contribute bytes before the snapshots. The host closes
the pipes without waiting for descendants, so later writes may fail with
a broken pipe. If capture fails while the child is running, the host requests
termination and reaps it before returning `ProcessFailed`. There is no retry.

On other hosts, and for `run` or the maximum `usize` limit on Linux, the
child writes directly to seekable temporary files. Storage for the full
output is unbounded even when the number of bytes appended is limited.

## Wait budgets

`run` and `run_limited` wait indefinitely. For either timed operation, a negative
budget fails with `ProcessFailed` before launch. Zero launches the child and checks
for immediate completion. The wait budget starts after launch and excludes
setup, termination, reaping and reading the captures. The call can therefore
take longer than the budget.

When the wait expires, the host requests forced termination of the direct
child, waits for exit and discards both captures. A successful cleanup
returns `WaitError.ProcessTimedOut` with both builders unchanged. A cleanup failure
returns `ProcessFailed`. Descendants can continue running. The command may already
have had effects, and the host never starts it again automatically. POSIX
embedders must leave reaping of these children to the runtime.

### Linux process groups

Use `run_group_timeout` when a command can launch helpers that should
receive the same termination request if the command times out. It has
the same arguments, capture limits and wait budget as `run_timeout`.
The child starts in a new session without a controlling terminal. Standard
input is still inherited. The native runtime requires `POSIX_SPAWN_SETSID`.
On unsupported hosts the operation returns `ProcessFailed` before launch.
Linux embedders must leave the default `SIGCHLD` disposition in place and
allow only the runtime to reap this child.

On expiry or a capture failure while the direct child is running, the
host sends `SIGKILL` to the initial process group before reaping the
direct child. Only the direct child is waited for. Helpers can leave
the group or change credentials and survive. A normal direct-child exit
ends the wait without a group signal, even if helpers remain.

## Errors

`process.Error` includes `mem.Error` for the builders and the command, and adds:

| Variant | When |
| --- | --- |
| `ProgramNotFound` | no program of that name, also on the `PATH` |
| `ProgramNotAllowed` | the host refused to start it, or the token lacks the right |
| `ProcessFailed` | the program could not be started or waited for, a capture read, write or close failed, or an argument holds a zero byte |

`process.WaitError` includes `process.Error` and adds `ProcessTimedOut`.
No variant shares its name with one of another error enum of `core`, so a program can
include `process.WaitError` beside `fs.Error`, `net.Error` or `random.Error`.

All operations attempt to close both captures even on error. A read or allocation
failure takes precedence over a close error. Bytes already appended stay in
the builders, and the child may already have run.

## Authority

All operations that start a program take `ref host.ProcessAccess`, the `process` leaf of the `Host`
(`host.take_process(move host)` takes it out). A library that reaches any operation needs
the permission `process` in `[permissions]` of `crank.toml`; without it the build
fails with E410 (SPEC.md, "Permissions").

## Targets

Use `--backend interpreter` or `--backend native` to run a program on
the current host. Use `crank build --target native` to build an executable.
For C output to compile separately with the Windows SDK, use
`crank build --emit c --target windows-msvc` on any host.
Wasm and WASI cannot start child programs. Both Wasm backends report
**E209** at the import of `core:process`.

## Windows executables

Program names and arguments must be valid UTF-8. Use a `.exe` file or omit
the extension. For a bare name the launcher searches nonempty `PATH`
entries in order. To run a file in the current directory, give an explicit
relative path such as `.\tool.exe`. The launcher passes the absolute
executable path to Windows and uses Microsoft C runtime argument quoting.
It does not invoke a shell or accept batch files.

A malformed argument or unsupported executable name returns `ProcessFailed`.
An exit code above 2,147,483,647 also returns `ProcessFailed` after the child has
run. Such a status cannot fit a nonnegative `i32`. The builders remain
unchanged in this case.

## Example

```crk test no-run
import "core:byte_builder"
import "core:process"

error Error { include process.WaitError }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "git")
    try process.add(mut command, "status")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let result = try process.run_timeout(host.process, command, mut output, mut errors, 4096, 5000)
    print(result.status, byte_builder.len(mut output), result.stdout_truncated)
    if result.stderr_truncated { print("stderr exceeded 4096 bytes") }
}
```

## Windows native implementation

The [argument encoder](../../runtime/c/c_process_windows_args.h)
converts a NUL-separated UTF-8 command to UTF-16 in caller storage. It rejects
malformed sequences, surrogate code points and out-of-range values. It keeps
the program name separate from the [Microsoft C runtime argument quoting
rules](https://learn.microsoft.com/en-us/cpp/c-language/parsing-c-command-line-arguments),
preserves empty arguments and rejects a line exceeding the
[CreateProcessW limit](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-createprocessw)
of 32,767 UTF-16 units including the terminator.

The child must use Microsoft CRT parsing. There is no shell expansion.
The [launcher](../../runtime/c/c_process_windows_spawn.h)
borrows three stream handles and passes only inheritable duplicates through
the [Windows handle list](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute).
It requires a caller that has checked the process right and resolved an absolute
executable path. The [runtime](../../runtime/c/c_process_windows_runtime.h)
creates two exclusive delete-on-close files. The child receives a duplicate
of standard input and write-only duplicates of the captures. If standard
input is closed, both Windows implementations give the child an empty
input stream. The parent waits for exit and rewinds both binary descriptors
before handing them to `core:process`. The descriptors stay above the three
standard stream slots even if the host closed those streams. A host embedding
this code must avoid launching an unrelated process that inherits every
handle while the temporary duplicates exist.

## Separate pipe experiment

The supported Windows operations use seekable files. The [private capture probe](../../runtime/c/c_process_windows_capture.h)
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
