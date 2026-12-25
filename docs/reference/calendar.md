# Gregorian dates and Unix time

Use `core:calendar` to translate between a civil date and an integer day
or second count. Supply the offset in **minutes east of UTC**. Use zero
for UTC. At the Unix epoch, a clock five hours west of UTC still reads
December 31.

```crk test
import "core:calendar"

test "show one instant at two offsets" {
    let west = try calendar.from_epoch_seconds(0, -300)
    assert(west.date == calendar.Date { year: 1969, month: 12, day: 31 })
    assert_equal(west.hour, 19)
    let instant = try calendar.to_epoch_seconds(west, -300)
    let east = try calendar.from_epoch_seconds(instant, 345)
    assert_equal(east.hour, 5)
    assert_equal(east.minute, 45)
    assert_equal(try calendar.to_epoch_days(east.date), 0)
}
```

`Date` holds `year`, `month` and `day`. `DateTime` holds `date`, `hour`,
`minute` and `second`. Each numeric field and the offset are `i32`.
These plain records carry no offset. Keep the offset alongside a local
time when you need to recover the original instant. The module allocates
no storage on the heap and requires no host grants.

| Operation | Contract |
| --- | --- |
| `is_leap_year(year)`, `days_in_month(year, month)` | Use Gregorian rules throughout years 1 through 9999, including dates before calendar reform. |
| `to_epoch_days(date)`, `from_epoch_days(days)` | Day zero is 1970-01-01. The inclusive `i64` range is -719162 through 2932896. |
| `to_epoch_seconds(local, offset)`, `from_epoch_seconds(seconds, offset)` | Unix seconds use signed `i64` counts and exactly 86400 seconds per day. The year limit applies after converting the instant to local time. |

Conversions validate their inputs. Handle `calendar.Error.YearOutOfRange` for
a year outside the supported range, `InvalidDate` for an impossible month
or day, `InvalidTime` for a time outside 00:00:00 through 23:59:59, and
`InvalidOffset` for offsets outside -1439 through 1439 minutes.
Fixed offsets carry no named zone rules or daylight saving transitions.
Leap seconds are excluded.

See [the calendar fixture](../../tests/pass/calendar.crk) for boundary cases.

For clock changes, see [time zone conversions](timezone.md).
