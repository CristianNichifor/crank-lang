# Writing to a caller-owned sink

Import `"core:io_sink"` to send bytes to a writable `host.Stream`, an open
`host.FileAccess` or caller-provided memory. The same generic function can
write to all three. The caller retains the file and decides when to sync
and close it. For reads from the same kinds of storage, see
[caller-owned sources](io-source.md).

```crk test
import "core:io_sink"

fn greeting(comptime T: Type, target: mut T) -> io_sink.Error!void where T: io_sink.Sink {
    try io_sink.write_all(mut target, "hello")
    try io_sink.write_all(mut target, "\n")
}

fn main(system: Host) -> io_sink.Error!void {
    mut scratch = [6]u8 { repeat 0 }
    mut saved = io_sink.Memory { out: scratch[0..], used: 0 }
    try greeting(mut saved)
    mut streams = move system
    try io_sink.write_all(mut streams.stdout, saved.out[0..saved.used])
}
```

```text
hello
```

Each memory write appends at `used`. A write that exceeds the remaining
space fails with `SinkFull` and leaves the previous bytes and count intact.
Pass a stream directly. A record containing a `ref host.Stream` cannot be a
[generic type argument](stored-views.md#reference-fields).

For custom sinks, implement `io_sink.Sink.write` to return the number of
leading bytes accepted. `write_all` skips empty input, retries only a short
write's remaining bytes and stops at the first error. A zero count fails
with `NoProgress` and an excessive count fails with `InvalidCount`. A
failure can leave a written prefix, so retrying the original input can
duplicate bytes. The loop allocates no buffer. See the
[short writer tests](../../tests/pass/io-sink-boundaries.crk).

Use `io_sink.write_all_counted(mut target, data, mut accepted)` to diagnose
a partial row. The call resets the caller's `usize` to zero, including for
empty input. Each successful short write advances the count. If the call
fails, the count excludes the failing write and any invalid count. The
host may have written part of the last request before returning an error.
Use this number as a lower bound. Resuming at that offset is safe only
when the sink guarantees that a failed write accepted no bytes.
