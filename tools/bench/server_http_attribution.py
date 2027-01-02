"""Offline accounting for saved HTTP driver reports. Run with report.json paths.

Older v1 reports keep counts only. Without a recorded final attempt, a
late send or outstanding exchange may have cost the last tick or an earlier
one. Keep that one tick unresolved per such peer.
"""
import argparse
from collections import Counter
import json
from pathlib import Path

from tools.bench import server_http_drivers as drivers
from tools.bench import server_http_readers as readers
from tools.bench import server_service as http


TICKS = http.WINDOW_SECONDS * http.SECOND // readers.TICK_NS


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid HTTP schedule count")
    return value


def attribute(window):
    """Check receipts and recover only positions forced by the reader loop."""
    if any("schedule" not in gen for gen in window["generators"]):
        raise ValueError("missing per-driver HTTP schedule")
    drivers.observe(window)
    clients = window["clients"]
    n = window["readers"]
    if [row["peer"] for row in clients] != readers.slots(n):
        raise ValueError("incorrect HTTP phase order")
    totals = Counter(opportunities=n * TICKS, earlier_opportunities=n * (TICKS - 1), final_opportunities=n)
    groups = [Counter() for _ in window["generators"]]
    cutoff_readers = 0
    final = []
    timed = "edge" in clients[0]
    for i, row in enumerate(clients):
        sent = count(row["verified_replies"])
        seconds = row["replies_per_second"]
        if len(seconds) != http.WINDOW_SECONDS or not all(count(value) for value in seconds):
            raise ValueError("missing HTTP reader progress")
        late = sent - sum(seconds)
        suffix = count(row["unsent_final_ticks"])
        delayed = count(row["late_send_ticks"])
        exchange = TICKS - sent - suffix - delayed
        if exchange < 0 or late not in (0, 1) or (late and suffix):
            raise ValueError("inconsistent HTTP reader counts")
        group = groups[i % len(groups)]
        group.update(verified_replies=sent, unsent_final_ticks=suffix,
                     late_send_ticks=delayed, exchange_ticks=exchange)
        # Driver assignments preserve the global phase even with two generators.
        budget = readers.TICK_NS - i * readers.TICK_NS // n
        if suffix:
            cutoff_readers += 1
            # One wake can leave several sends unattempted. Only the last
            # belongs to the final opportunity for this peer.
            delay = row["unsent_final_late_us"]
            if delay is None or round(delay * 1000) < budget + (suffix - 1) * readers.TICK_NS:
                raise ValueError("HTTP cutoff before the end of the window")
        elif row["unsent_final_late_us"] is not None:
            raise ValueError("unexpected HTTP cutoff timing")
        missed = TICKS - sent
        state = "unsent_final_ticks" if suffix else "unresolved" if missed else "sent"
        if timed:
            state = drivers.edge_state(row, budget)
            if suffix:
                edge = row["edge"]
                limit = budget + (suffix - 1) * readers.TICK_NS
                cutoff = ("already_late" if edge["entry_ns"] >= limit
                          else "timer" if edge["resumed_ns"] >= limit else "after_resume")
                group[cutoff] += suffix
        unresolved = int(state == "unresolved")
        loss = int(state in drivers.MISS_COUNTS)
        totals.update(verified_replies=sent, in_window_replies=sent - late, late_replies=late,
                      skipped_ticks=missed, final_skipped_min=loss,
                      earlier_skipped_min=missed - loss - unresolved,
                      unresolved_skips=unresolved, final_late_replies=late * (1 - unresolved - loss),
                      unresolved_late_replies=late * unresolved)
        if timed:
            totals["earlier_late_replies"] += late * loss
        if loss or unresolved or late:
            label = "unsent" if suffix else "late_reply" if state == "sent" else state
            final.append({"peer": row["peer"], "remaining_ns": budget, "state": label,
                          "late_reply": bool(late), "cutoff_ticks": suffix})
    for group, generator in zip(groups, window["generators"], strict=True):
        timing = generator["schedule"]
        if (group["verified_replies"] != generator["verified_replies"]
                or any(group[k] != count(timing[k]) for k in drivers.MISS_COUNTS)):
            raise ValueError("HTTP driver and reader schedules disagree")
        for key in drivers.CUTOFFS:
            value = count(timing["final_by_cutoff"][key])
            if timed and value != group[key]:
                raise ValueError("HTTP edge and driver cutoffs disagree")
            totals["cutoff_" + key] += value
        totals.update({k: group[k] for k in drivers.MISS_COUNTS})
    if (any(totals[key] != count(window[key]) for key in
            ("verified_replies", "in_window_replies", "late_replies", "skipped_ticks"))
            or totals["verified_replies"] != window["send_schedule"]["sends"]
            or cutoff_readers != window["send_schedule"]["readers_with_unsent_final_tick"]):
        raise ValueError("HTTP window and reader counts disagree")
    result = {"readers": n, "number": window["number"], "drivers": window["drivers"],
              "counts": dict(totals), "final_exceptions": final}
    if timed:
        result["boundaries"] = drivers.boundaries(window)
    return result


def analyze(report):
    """Retain the complete 1/2/2/1 trial and its strict four-second denominator."""
    if (report["schema"] != "crank.http-reader-drivers.v1" or report["status"] != "passed"
            or report["target"] != readers.SIZE or report["pipeline"] != 1
            or report["tick_ns"] != readers.TICK_NS or report["window_seconds"] != http.WINDOW_SECONDS
            or tuple(report["reader_counts"]) != readers.READERS):
        raise ValueError("unsupported HTTP driver report")
    if (count(report.get("idle_closed")) != readers.SIZE - 1
            or count(report.get("reopened_items")) != http.CLIENTS + 1):
        raise ValueError("incomplete HTTP drain or recovery")
    stage, = report["stages"]
    windows = stage["windows"]
    width = len(drivers.ORDER)
    if (stage["status"] != "passed" or not stage["compare_drivers"] or stage["occupied"] != readers.SIZE
            or stage["windows_per_cohort"] != width or len(windows) != width * len(readers.READERS)):
        raise ValueError("incomplete HTTP driver stage")
    comparisons = [drivers.compare(n, windows[index * width:(index + 1) * width])
                   for index, n in enumerate(readers.READERS)]
    if comparisons != stage["comparisons"]:
        raise ValueError("stored HTTP driver comparisons disagree")
    rows = [attribute(window) for window in windows]
    if len({"boundaries" in row for row in rows}) != 1:
        raise ValueError("incomplete HTTP edge comparison")
    totals = Counter()
    for row in rows:
        totals.update(row["counts"])
    budgets = [event["remaining_ns"] for row in rows for event in row["final_exceptions"]
               if event["state"] == "unsent"]
    return {"host": report["host"], "counts": dict(totals), "windows": rows,
            "max_unsent_final_budget_ns": max(budgets, default=None)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    args = parser.parse_args()
    try:
        results = [analyze(json.loads(path.read_text(encoding="utf-8"))) for path in args.reports]
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AssertionError) as exc:
        parser.error(str(exc))
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
