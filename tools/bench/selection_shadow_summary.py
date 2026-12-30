#!/usr/bin/env python3
"""Compare saved test selection shadow reports. Reads JSON only and never runs a test.

    python3 tools/bench/selection_shadow_summary.py edit-1.json edit-2.json
    python3 tools/bench/selection_shadow_summary.py --json edit-*.json

Exit status: 0 without missed failures, 1 with at least one, 2 for an invalid report.
See docs/guides/test-selection.md.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crank_lang.tooling.selection_shadow import FORMAT, _digest


FORMAT_SUMMARY = "crank.test-selection-summary.v1"
FULL = {"cold", "previous-failure", "context", "inventory", "foreign", "unsupported"}
COMPARED = {"external", "changed", "unchanged"}
COUNTS = ("executed", "retained", "omittable", "failed", "missed", "retained_failures", "retained_passes")


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _consistent(report):
    """Check the fields used here against each other, as well as the checksum."""
    if not isinstance(report, dict) or report.get("format") != FORMAT or report.get("backend") != "interpreter":
        return False
    if report.get("report_digest") != _digest({k: v for k, v in report.items() if k != "report_digest"}):
        return False
    rows, reason = report.get("tests"), report.get("reason")
    if (not isinstance(report.get("entry"), str) or not isinstance(reason, str) or not isinstance(rows, list)
            or not all(_strings(report.get(key)) for key in ("selected", "executed", "failed", "missed_failures"))
            or not all(isinstance(row, dict) and isinstance(row.get("name"), str) and isinstance(row.get("reason"), str)
                       and _strings(row.get("always")) for row in rows)):
        return False
    compared = reason == "compare"
    if not compared and reason not in FULL or report.get("mode") != ("affected" if compared else "all"):
        return False
    if any(row["reason"] not in (COMPARED if compared else {reason}) for row in rows):
        return False
    # Every declared test must have executed. Each has at most one failure line.
    kept = [row["name"] for row in rows if row["reason"] != "unchanged"]
    failed, missed = Counter(report["failed"]), Counter(report["missed_failures"])
    return ([row["name"] for row in rows] == report["executed"] and kept == report["selected"]
            and len(report["failed"]) <= len(rows) and missed <= failed
            and (failed - missed).total() <= len(kept))


def load(path):
    path = Path(path)
    try:
        if not path.is_file(): raise ValueError("not a regular file")
        report = json.loads(path.read_text(encoding="utf-8"))
        if not _consistent(report): raise ValueError("unrecognized or inconsistent contents")
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f"Invalid selection report {path}: {error}") from error
    return report


def measure(report):
    """Counts for one report. An unattributed failure line stays a miss."""
    rows = report["tests"]
    retained, failed, missed = len(report["selected"]), len(report["failed"]), len(report["missed_failures"])
    external = [row for row in rows if row["reason"] == "external"]
    return {
        "entry": report["entry"], "reason": report["reason"], "compared": report["reason"] == "compare",
        "executed": len(rows), "retained": retained, "omittable": len(rows) - retained,
        "failed": failed, "missed": missed, "retained_failures": failed - missed,
        "retained_passes": retained - (failed - missed),
        "retained_by_reason": dict(sorted(Counter(row["reason"] for row in rows if row["reason"] != "unchanged").items())),
        # One test can have several causes. An empty list means that only the
        # preceding snapshot kept it.
        "external_causes": dict(sorted(Counter(cause for row in external
                                               for cause in row["always"] or ["previous-snapshot"]).items())),
        "missed_failures": report["missed_failures"],
    }


def _total(rows):
    total = {"reports": len(rows), **{key: sum(row[key] for row in rows) for key in COUNTS}}
    for key in ("retained_by_reason", "external_causes"):
        total[key] = dict(sorted(sum((Counter(row[key]) for row in rows), Counter()).items()))
    return total


def summarize(paths):
    paths = [Path(path) for path in paths]
    # Two identical unchanged runs are separate observations. One file is not.
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("The same selection report was given twice")
    rows = [{"path": str(path), **measure(load(path))} for path in paths]
    return {"format": FORMAT_SUMMARY, "reports": rows, "all": _total(rows),
            "compared": _total([row for row in rows if row["compared"]])}


def render(summary):
    lines = [f"{'executed':>8} {'retained':>8} {'omittable':>9} {'failed':>6} {'missed':>6}  reason            report"]
    for row in summary["reports"]:
        lines.append(f"{row['executed']:>8} {row['retained']:>8} {row['omittable']:>9} {row['failed']:>6} "
                     f"{row['missed']:>6}  {row['reason']:<16}  {json.dumps(row['path'])}")
    compared = summary["compared"]
    lines.append(f"Compared runs: {compared['reports']} of {summary['all']['reports']}. "
                 f"Retained {compared['retained']} of {compared['executed']} cases, "
                 f"{compared['retained_passes']} of them passed.")
    for title, key in (("Retained by reason", "retained_by_reason"), ("External causes", "external_causes")):
        if compared[key]:
            lines.append(f"{title}: " + ", ".join(f"{json.dumps(name)} {count}" for name, count in compared[key].items()))
    if compared["failed"]:
        lines.append(f"Missed {compared['missed']} of {compared['failed']} failures in compared runs.")
    else:
        lines.append("No failures in compared runs, so these reports give no evidence about misses.")
    for row in summary["reports"]:
        lines.extend(f"MISSED {json.dumps(row['path'])}: {json.dumps(line)}" for line in row["missed_failures"])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare saved selection shadow reports without running tests.")
    parser.add_argument("reports", nargs="+", type=Path, metavar="REPORT")
    parser.add_argument("--json", action="store_true", help="print the per-report and total counts as JSON")
    args = parser.parse_args(argv)
    try:
        summary = summarize(args.reports)
    except (OSError, ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True, indent=2) if args.json else render(summary))
    return 1 if summary["all"]["missed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
