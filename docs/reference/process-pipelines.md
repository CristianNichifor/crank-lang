# Two-stage process pipelines

Use `process.pipeline_timeout` on Linux to feed a byte slice through two
concurrent programs. Both commands borrow the same `host.process` grant.
A permissions table must allow `process` for the calling library. Neither
stage runs through a shell. Arguments, PATH lookup, working directory and
environment follow [process.run](process.md).

This example uses two local Python programs to uppercase the input and count
the bytes. Install Python 3 on PATH to run the example. It prints `0 0 1`
because the second program writes the one-byte decimal count `5`.

```crk test no-run
import "core:byte_builder"
import "core:process"

fn main(host: Host) -> process.WaitError!void {
    mut heap = system_allocator()
    mut upper = try process.command(mut heap, "python3")
    try process.add(mut upper, "-c")
    try process.add(mut upper, "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read().upper())")
    mut count = try process.command(mut heap, "python3")
    try process.add(mut count, "-c")
    try process.add(mut count, "import sys; sys.stdout.write(str(len(sys.stdin.buffer.read())))")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let result = try process.pipeline_timeout(host.process, upper, count, "hello", mut output, mut errors, 256, 5000)
    print(result.first_status, result.second_status, byte_builder.len(mut output))
}
```

## Input, backpressure and capture

The first child receives only the supplied bytes followed by EOF. The host
uses a local socket pair for stdin and retries short writes while draining
the captures. A closed input discards any unsent suffix. The first child's
stdout feeds the second child's stdin through a kernel pipe. Closing the
reader early can cause a broken pipe in the first child. Inspect **both**
statuses, including nonzero exits and signals, before using the output.

The host appends at most `limit` bytes of second-stage stdout to `output`
and at most `limit` bytes of combined stderr to `errors`. Stderr order across
children depends on scheduling. The `Pipeline` fields `stdout_truncated`
and `stderr_truncated` report overflow independently, including at a zero
limit. Each temporary file holds at most `limit + 1` bytes. The maximum
`usize` limit is rejected before launch. The input length, kernel buffers,
argument storage and each child's own resource use are separate from these
capture limits.

## Failure and cleanup

The shared wait starts after both launches. A negative budget fails before
either launch. Zero checks for immediate completion. Expiry stops and reaps
both remaining direct children and returns `WaitError.ProcessTimedOut` without
changing the builders. Setup and cleanup can exceed the budget. A second
launch failure also stops and reaps the first child. Its effects may already
be visible. There is no automatic retry.

The host polls both direct children and reaps each as soon as it observes
the exit, even if the other stage is still running. Once both exit, the
host snapshots pending output. It does not wait for descendants or terminate
them. Embedders must leave reaping to the runtime.

As with other [child operations](process.md),
a builder error can leave a partial append. The interpreter and native
runtime return `ProcessFailed` before launch outside Linux. Both Wasm backends
reject the module import with E209.
