# Time (`time`)

`time` is built in, like `task`: no import. Reading or waiting on the host
clock is authority, so every call that does takes a `time.Clock`, and the only
clock that reads the host comes from the `Host` token. A library that needs the
time takes a `time.Clock` parameter; `crank effects` reports its use as the
`clock` permission. SPEC.md, "Clocks and deadlines", is the full contract.

| Call | Result |
| --- | --- |
| `time.monotonic(host)` | the host clock, a `time.Clock`; it borrows the `Host` |
| `time.test_clock()` | a clock that always reads 0 and never waits; needs no capability |
| `time.now(clock)` | a `time.Instant` of the monotonic clock: only differences mean something |
| `time.since_epoch(clock)` | a `time.Duration`: wall-clock time since 1970-01-01 00:00 UTC; it can step |
| `time.sleep(clock, span)` | waits at least `span`; zero or less returns at once |
| `time.from_nanos(n)`, `from_millis(n)`, `from_seconds(n)` | a `time.Duration` from an `i64` |
| `time.as_nanos(span)`, `as_millis(span)`, `as_seconds(span)` | the span as `i64`, truncated toward zero |

Elapsed time is `time.now(clock) - start`; wall-clock seconds and nanoseconds
are `time.as_seconds(wall)` and `time.as_nanos(wall) - time.as_seconds(wall) *
1000000000`. Natively the calls are `clock_gettime`, `timespec_get` and
`nanosleep`; under `--wasi` they are `clock_time_get` and `poll_oneoff`; other
Wasm hosts serve `env.monotonic_ns`, `env.wall_ns` and `env.sleep_ns`. A refused
clock call traps, including an error in a WASI clock event. A nonpositive
sleep or a sleep on the test clock makes no clock or wait call.

The JavaScript runner accepts synchronous `io.monotonic_ns()`, `io.wall_ns()`
and `io.sleep_ns(nanos)` callbacks. Use nanoseconds as BigInt values and throw
on refusal. A simulated wait should advance the simulated monotonic clock.
An early wake causes another wait for the remaining span.

```crk
fn main(host: Host) -> task.Error!void {
    let clock = time.monotonic(host)
    let start = time.now(clock)
    time.sleep(clock, time.from_millis(2))
    print(time.as_nanos(time.now(clock) - start) >= 2000000)
    print(time.as_seconds(time.since_epoch(clock)) > 0)
}
```

Cases: `tests/pass/time-types.crk`, `tests/pass/time-wall-sleep.crk`.
