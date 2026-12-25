# Converting times across clock changes

Use `core:timezone` with a caller-supplied table for one zone. Pin the
zone name, IANA tzdb release and coverage dates alongside your data.
This example uses America/New_York from tzdb 2026f for the UTC year
2024. The clocks went back on November 3, so a meeting at 01:30 local
time has two possible start times.

```crk test
import "core:calendar"
import "core:timezone"

test "schedule the second 01:30 in New York" {
    let zone = [3]timezone.Span {
        timezone.Span { start: 1704067200, end: 1710054000, offset: -18000 },
        timezone.Span { start: 1710054000, end: 1730613600, offset: -14400 },
        timezone.Span { start: 1730613600, end: 1735689600, offset: -18000 },
    }
    let date = calendar.Date { year: 2024, month: 11, day: 3 }
    let meeting = calendar.DateTime { date, hour: 1, minute: 30, second: 0 }
    let times = try timezone.resolve(view(zone), meeting)
    assert_equal(times.earlier, 1730611800)
    assert_equal(times.later, 1730615400)
    let reading = try timezone.from_epoch_seconds(view(zone), times.later)
    assert(reading.local == meeting)
    assert_equal(reading.offset, -18000)
}
```

Each span includes its `start` and excludes its `end`, both Unix seconds
(`i64`). The offset is **seconds east of UTC** (`i32`).
[Fixed-offset calendar calls](calendar.md) use minutes. Leap seconds are
excluded. `resolve` returns the same instant in both fields for a unique
reading. A forward jump can skip a local time (`Gap`). A backward jump
can repeat one (a fold). Choose the earlier or later instant explicitly.

## Table contract

Both conversions call `validate` before lookup. Supply 1 through 1024
contiguous nonempty spans in UTC order. Endpoints must lie between
-62135683200 and 253402387200 inclusive, allowing one day of padding
around Gregorian years 1 through 9999. Each offset must be strictly
between -86400 and 86400. Local starts and local ends must each be
nondecreasing. Only neighboring spans may overlap in local time.
Violations report `TooManyIntervals`, `InvalidOffset` or `InvalidTable`.
Calendar validation errors propagate.

Coverage is finite. Lookups outside the covered UTC or local range
return `OutsideTable`. Only instants in the table count toward a fold.
Include padding on both sides of the intended window to capture both
occurrences near a boundary. Validation cannot detect missing clock
changes inside a span. Check the table against the pinned source when
updating it. The [fixture](../../tests/pass/timezone.crk) also covers
Australia/Lord_Howe's half-hour change.

The module reads no files, environment or host clock and requires no
grants. It accepts expanded spans directly, with no TZif parser or
recurrence expansion. Each operation takes linear time and constant
extra space on all four backends.
