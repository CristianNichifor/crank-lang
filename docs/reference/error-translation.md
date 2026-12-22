# Preserving a typed cause across an error boundary

A public API can report a stable error while its caller retains the precise
cause. In a `catch` handler, pass the caught error and the replacement to
`error_context.translate`. The function writes `Some(cause)` to the supplied
`option.Option` slot and returns the replacement. The surrounding `fail`
checks that replacement against the function's declared error type.

```crk test
import "core:error_context" as ctx
import "core:option"

error Parse { Missing = "missing", Invalid = "invalid" }
error Settings { BadPort = "bad port" }

fn port() -> Parse!u16 {
    fail Parse.Missing
}

fn read(trace: mut ctx.Trace, saved: mut option.Option(Parse)) -> Settings!u16 {
    let n = port() catch |why| {
        ctx.note(mut trace, "parse port", error_name(why))
        fail ctx.translate(mut saved, why, Settings.BadPort)
    }
    return n
}

test "report the public error and recover its original cause" {
    mut slots = [1]ctx.Frame { ctx.empty() }
    mut trace = ctx.start(mut slots[0..])
    mut saved: option.Option(Parse) = option.Option.None
    let n = read(mut trace, mut saved) catch |why| {
        assert_equal(why, Settings.BadPort)
        assert_equal(option.unwrap_or(saved, Parse.Invalid), Parse.Missing)
        assert_equal(ctx.at(mut trace, 0).location, "")
        return
    }
    assert(false)
}
```

Use `ctx.note` for an operation label and cause with an empty location.
For a [source location](error-context.md#recording-propagation-sites), call
`ctx.record` with `source.location()` at the handling site. Ordinary `try`
does neither. To keep the same error, use `fail why`.

The typed slot works even when the frame slice is full or empty. Each
translation overwrites its slot. Success leaves it unchanged. Initialize it
to `option.Option.None` before an independent attempt if absence matters.
Resetting the trace affects only the frames' visible count and truncation
flag. Neither helper allocates for error enums. The
[translation fixture](../../tests/pass/error-propagation.crk) checks zero,
one and two available frames and the order of deferred cleanup.
