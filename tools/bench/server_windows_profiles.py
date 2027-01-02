"""Compare two saved, instrumented Windows churn reports without running a server."""
import argparse
import json
from pathlib import Path
import re
import statistics

from tools.bench import server_windows_churn as churn


def private_bytes(sample, handles):
    if sample["handles"] != handles:
        raise ValueError("unexpected handle count during refill or recovery")
    value = sample["private_committed_bytes"]
    if type(value) is not int or value <= 0:
        raise ValueError("invalid private committed memory sample")
    return value


def summarize(report, arrivals, *, resident=False):
    if report.get("resident", False) is not resident:
        raise ValueError("unexpected resident control")
    if report["passed"] is not True or report["profile_allocations"] is not True or report["exit_code"] != 0:
        raise ValueError("need a successful profiled trial with a clean exit")
    expected = dict(arrivals=arrivals, slots=churn.SLOTS, requested_windows=churn.LONG_RUN,
                    round_seconds=churn.MATCHED_SECONDS, ramp_seconds=churn.RAMP_SECONDS,
                    target_lifetime_seconds=churn.resident_lifetime() if resident else churn.LIFETIME_SECONDS)
    for field, value in expected.items():
        if type(report[field]) is not int or report[field] != value:
            raise ValueError(f"expected {field}={value}")
    connections, replies = churn.verify_windows(report)
    if (report["connections"], report["replies"], report["reused_slots"]) != (
        connections, replies, connections - churn.SLOTS
    ):
        raise ValueError("churn totals disagree with completed windows")
    totals = report["crank_allocations"]
    churn.verify_allocations(totals)
    handles = report["before_traffic"]["handles"]
    if type(handles) is not int or handles <= 0:
        raise ValueError("invalid initial handle count")
    before = private_bytes(report["before_traffic"], handles)
    for row in report["windows"]:
        private_bytes(row["full"], handles + churn.SLOTS)
        if resident and row["window"] < churn.LONG_RUN:
            private_bytes(row["boundary"], handles + churn.SLOTS)
        else:
            private_bytes(row["drained"], handles)
            private_bytes(row["boundary"], handles)
    tail = report["idle_tail"]
    if [sample["seconds"] for sample in tail] != [15, 30, 45, 60]:
        raise ValueError("incomplete idle minute")
    idle = [private_bytes(sample, handles) for sample in tail]
    blocks = churn.stability_summary(report["windows"])
    if blocks != report["boundary_six_round_medians"]:
        raise ValueError("boundary medians disagree with samples")
    growth = idle[-1] - before
    return {
        "arrivals": arrivals, "connections": connections, "replies": replies, "baseline_handles": handles,
        "crank_allocations": totals, "before_traffic_private_bytes": before,
        "boundary_private_medians_bytes": [block["private_committed_bytes"] for block in blocks],
        "idle_private_bytes": idle, "private_growth_bytes": growth,
        "growth_exceeds_peak_live_bytes": growth > totals["peak_live_bytes"],
    }


def compare(serial, other, *, resident=False):
    revision = serial["revision"]
    if not re.fullmatch("[0-9a-f]{40}", revision) or revision != other["revision"]:
        raise ValueError("expected the same full revision")
    if not serial["host"].startswith("Windows-") or serial["host"] != other["host"]:
        raise ValueError("expected matching Windows platform strings")
    first = summarize(serial, 1)
    second = summarize(other, 1 if resident else 32, resident=resident)
    label = "resident" if resident else "burst"
    if resident:
        # Only the full samples have the same occupancy throughout both runs.
        for report, summary in ((serial, first), (other, second)):
            windows = report["windows"]
            summary["full_private_medians_bytes"] = [
                statistics.median(row["full"]["private_committed_bytes"] for row in windows[i:i + 6])
                for i in range(0, len(windows), 6)
            ]
    return {
        "revision": revision, "platform": serial["host"], "serial": first, label: second,
        f"{label}_minus_serial": {
            "private_growth_bytes": second["private_growth_bytes"] - first["private_growth_bytes"],
            "peak_live_bytes": second["crank_allocations"]["peak_live_bytes"]
                               - first["crank_allocations"]["peak_live_bytes"],
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("serial", type=Path, help="windows-churn.json with one arrival")
    parser.add_argument("other", type=Path, help="windows-churn.json with 32 arrivals or resident control")
    parser.add_argument("--resident", action="store_true", help="compare serial refills with persistent peers")
    args = parser.parse_args()
    try:
        reports = [json.loads(path.read_text(encoding="utf-8")) for path in (args.serial, args.other)]
        result = compare(*reports, resident=args.resident)
        print(json.dumps(result, indent=2, allow_nan=False))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, AttributeError) as error:
        parser.error(f"cannot compare churn reports: {error}")
