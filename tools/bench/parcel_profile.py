"""Non-overlapping compiler phase totals for one parcel session request."""
from collections import Counter
from statistics import median

from crank_lang.support.compiler_profile import CompilerProfiler, phase


ROOT = "parcel session request"
LABELS = {
    "semantic session collection graph": "graph",
    "semantic session policy pins": "pins",
    "semantic session manifest verification": "verify",
    "semantic session runtime identity": "identity",
    "semantic session hit return copy": "return_copy",
    "semantic session miss checking/lowering": "check",
    "semantic session snapshot copy": "snapshot",
    "semantic session discovery": "discovery",
    "semantic session dependency manifest": "manifest",
    ROOT: "other",
}


def attribute(events):
    """Charge each exclusive interval to its nearest labelled ancestor."""
    by_id = {event["id"]: event for event in events}
    roots = [event for event in events if event["parent_id"] is None]
    if len(roots) != 1 or roots[0]["phase"] != ROOT:
        raise ValueError("Expected one profiled parcel session request")
    totals = dict.fromkeys(LABELS.values(), 0)
    counts = Counter()
    for event in events:
        owner = event
        while owner["phase"] not in LABELS:
            owner = by_id[owner["parent_id"]]
        totals[LABELS[owner["phase"]]] += event["exclusive_ns"]
        if event["phase"] in LABELS:
            counts[LABELS[event["phase"]]] += 1
    elapsed = roots[0]["inclusive_ns"]
    if sum(totals.values()) != elapsed:
        raise ValueError("Parcel phase totals do not reconcile with the request")
    return dict(total_ns=elapsed, phases_ns=totals, counts=dict(counts))


class ProfileRequest:
    """Only session.compile is inside the recorder, including expected failures."""
    def __init__(self, compile_entry):
        self.compile_entry = compile_entry

    def __call__(self, entry):
        with CompilerProfiler() as self.recorder, phase(ROOT):
            return self.compile_entry(entry)

    def report(self, state):
        result = attribute(self.recorder.events)
        counts = result["counts"]
        if state == "hit":
            for key, n in {"verify": 2, "graph": 2, "pins": 2, "return_copy": 1,
                           "check": 0, "discovery": 0}.items():
                if counts.get(key, 0) != n:
                    raise ValueError(f"Unexpected warm {key} count: {counts}")
        elif state == "miss" and (counts.get("check") != 1 or counts.get("snapshot") != 1):
            raise ValueError(f"Expected one fresh check and snapshot: {counts}")
        return result


def summary(rows):
    print("### Session attribution in a separate instrumented replay")
    print("Median milliseconds per request. Individual medians need not sum to the median total.\n")
    print("| Stage | Requests | Total | " + " | ".join(LABELS.values()) + " |")
    print("|---|" + "---:|" * (len(LABELS) + 2))
    for stage in dict.fromkeys(row["phase"] for row in rows):
        selected = [r["profile"] for r in rows if r["phase"] == stage and (
            stage in ("prime", "warm") or r["affected"])]
        values = [median(p["total_ns"] for p in selected)]
        values.extend(median(p["phases_ns"][key] for p in selected) for key in LABELS.values())
        print(f"| {stage} | {len(selected)} | " + " | ".join(f"{n / 1e6:.3f}" for n in values) + " |")
