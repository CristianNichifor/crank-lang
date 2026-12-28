# Do log summaries need a time-zone database?

The current report groups entries by service. The [parser](entry.crk)
checks the shape of the UTC timestamp, then returns only the service name,
failure flag and duration. The [parser tests](checks.crk) even accept
`9999-99-99T99:99:99Z`. Interpreting every timestamp as a date would
change accepted input and add work to every line.

Consider counting requests per local hour at a New York office. On
November 3, 2024, the UTC readings 05:30 and 06:30 both correspond to
01:30 local time. An hourly report that distinguishes the two hours
needs the offset as part of the grouping key. The current report counts
both requests for the service, just as it would at two ordinary hours.
Across midnight, the UTC time 2024-01-02T00:30:00Z belongs to January 1
at the office. This matters for a daily report, which the tool does not
produce.

The existing [finite spans](../../docs/reference/timezone.md) cover these
examples. The [fixture](../../tests/pass/timezone.crk) uses three spans per
zone for the UTC year 2024. That is 60 bytes of field data per zone
(two 64-bit endpoints and one 32-bit offset per span), excluding any
alignment or container overhead. For this table, each [conversion](../../core/timezone.crk)
validates three spans and examines at most three more during lookup.
These are operation bounds. No elapsed time or backend memory size was
measured.

## Reproduce the comparison

Run from the repository root with Python and a local copy of IANA tzdb
2026f. Set `TZDIR` to the directory containing `tzdata.zi` and the compiled
zone files. The check reads those exact files and refuses other releases.
It compares the fixture data with Python's local clock readings and
round-trips both candidates at a fold. A skipped clock reading has no
valid round trip. The finite window deliberately excludes its upper
endpoint and any instant before its lower endpoint.

```sh
TZDIR=/usr/share/zoneinfo python3 - <<'PY'
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import os
import re

from applications.log_summary.oracle import summary

data = Path(os.environ["TZDIR"])
assert (data / "tzdata.zi").read_text().splitlines()[0] == "# version 2026f"
fixture = Path("tests/pass/timezone.crk").read_text()
spans = [tuple(map(int, row)) for row in
         re.findall(r"span\((\d{10}), (\d{10}), (-?\d+)\)", fixture)]
assert len(spans) == 6
epoch = datetime(1970, 1, 1)
for name, table in (("America/New_York", spans[:3]), ("Australia/Lord_Howe", spans[3:])):
    with (data / name).open("rb") as source:
        zone = ZoneInfo.from_file(source)
    first, last = table[0][0], table[-1][1]
    for instant in (first - 1, last):
        assert not any(a <= instant < b for a, b, offset in table)
    for start, end, offset in table:
        for instant in (start, (start + end) // 2, end - 1):
            wall = epoch + timedelta(seconds=instant + offset)
            reading = datetime.fromtimestamp(instant, zone)
            assert reading.replace(tzinfo=None) == wall
            assert reading.utcoffset() == timedelta(seconds=offset)
    # Probe ordinary times and the midpoint of each jump.
    probes = [((a + b) // 2 + o, 1) for a, b, o in table]
    for (_, end, before), (start, _, after) in zip(table, table[1:]):
        assert start == end
        probes.append((start + (before + after) // 2, 0 if after > before else 2))
    for seconds, count in probes:
        wall = epoch + timedelta(seconds=seconds)
        expected = set()
        for fold in (0, 1):
            utc = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if utc.astimezone(zone).replace(tzinfo=None) == wall:
                expected.add(int(utc.timestamp()))
        candidates = {seconds - o for a, b, o in table if a <= seconds - o < b}
        assert candidates == expected and len(candidates) == count
    print(name, "matched")

def report(hours):
    return summary(b"".join(b"2024-11-03T" + h + b":30:00Z INFO api 5 ok\n" for h in hours))

assert report([b"05", b"06"]) == report([b"12", b"13"])
print("Service summary unchanged")
PY
```

With local tzdb 2026f, both zones matched and the two service summaries
were identical. This checks the data and the Python reference model.
The Crank fixture separately exercises conversion and error handling
on the language backends.

Defer a database converter until a real report needs named local dates
and maintaining finite spans by hand becomes impractical. Such a report
would need to define its coverage, handling of repeated hours and policy
for invalid calendar fields before changing the parser.
