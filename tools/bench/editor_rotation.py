"""Bounded live-project rotation for the offline module slot experiment."""
from math import isfinite
from pathlib import Path
from statistics import median
from time import perf_counter

from crank_lang.tooling import lsp_server
from tools.bench import benchmark_lsp as bench, editor_pairs
from tools.bench.profile_lsp_opener import peak_rss_kib

LIMIT = 2
PROJECTS = ("kv", "formatter", "build_tool")


def schedule():
    # Keep one live donor while repeatedly retiring and reopening the other
    # entry. Finally open a third project at capacity, then drain the server.
    live = []
    for name in PROJECTS * 3:
        if len(live) == LIMIT:
            yield "didClose", live.pop(0), tuple(live)
        live.append(name)
        yield "didOpen", name, tuple(live)
    live.append(PROJECTS[0])
    yield "didOpen", PROJECTS[0], tuple(live)
    while live:
        yield "didClose", live.pop(0), tuple(live)


def observed_server(snapshots, events):
    class Observed(lsp_server.Server):
        def __init__(self, output):
            super().__init__(output, stores=LIMIT)

        def handle(self, message):
            reply = super().handle(message)
            if message.get("method") in ("textDocument/didOpen", "textDocument/didClose"):
                snapshots.append(dict(uri=message["params"]["textDocument"]["uri"],
                                      action=message["method"].split("/")[1],
                                      held=list(self.stores.held), documents=list(self.documents),
                                      events=len(events), peak_rss_kib=peak_rss_kib()))
            return reply

    return Observed


def inputs(root, verify):
    apps = {name: bench.project_inputs(root / name, *bench.PROJECTS[name]) for name in PROJECTS}
    initial = dict(apps[PROJECTS[0]][0], workspaceFolders=[
        dict(name=name, uri=(root / name).as_uri()) for name in PROJECTS])
    expected = {}
    for _, _, live in schedule():
        if live in expected:
            continue
        documents = [apps[name][1] for name in live]
        expected[live] = {}
        for name in live:
            query = apps[name][3]
            answer = bench.fresh_answers(initial, documents, query)
            verify(answer, query, apps[name][2]["textDocument"]["uri"])
            expected[live][name] = answer
    return initial, apps, expected


def replay(client, workload, check_bundled):
    initial, apps, expected = workload
    response = client.request("initialize", initial)
    if "error" in response:
        raise AssertionError(response["error"])
    client.notify("initialized", {})
    opens = []
    for action, name, live in schedule():
        document = apps[name][1]
        if action == "didOpen":
            start = perf_counter()
            _, end = bench._open_clean(client, document, False)
            opens.append(dict(project=name, open_ms=(end - start) * 1000))
        else:
            uri = document["textDocument"]["uri"]
            client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        # Drain publications before the next change, including close. A
        # surviving project may still reference units shared with the donor.
        for active in reversed(live):
            elapsed = bench.require_parity(client, apps[active][3], expected[live][active],
                                           f"{action} {name}: {active}", references_first=active != name)
            if active == name:
                opens[-1]["through_navigation_ms"] = opens[-1]["open_ms"] + elapsed * 1000
            check_bundled(client, apps[active][1])
    return dict(opens=opens)


def session_peak(snapshots, final):
    # Linux VmHWM samples can fluctuate. Keep each raw observation and
    # report the largest seen, including the final measurement at shutdown.
    peak = 0
    for step, snap in enumerate([*snapshots, {"peak_rss_kib": final}], 1):
        value = snap["peak_rss_kib"]
        if type(value) is not int or value <= 0:
            raise ValueError(f"RSS sample {step}: expected positive integer KiB, observed {value!r}")
        peak = max(peak, value)
    return peak


def validate(row, root, arm, check_event):
    paths = {name: str(root / name / "main.crk") for name in PROJECTS}
    held = []
    offers = 0
    opened = []
    for step, ((action, name, live), snap) in enumerate(zip(schedule(), row["snapshots"], strict=True), 1):
        entry = paths[name]
        if action == "didClose":
            if entry in held:
                held.remove(entry)
        elif len(held) < LIMIT:
            if held:
                if offers >= len(row["events"]):
                    raise ValueError("missing donor")
                check_event(row["events"][offers], entry, arm)
                offers += 1
            held.append(entry)
            opened.append(name)
        else:
            opened.append(name)
        expected = dict(action=action, uri=Path(entry).as_uri(), documents=[paths[p] for p in live],
                        held=held, events=offers)
        for key, value in expected.items():
            if type(snap[key]) is not type(value) or snap[key] != value:
                raise ValueError(f"{arm} step {step} {action} {name} {key}: "
                                 f"expected {value!r}, observed {snap[key]!r}")
    peak = session_peak(row["snapshots"], row["shutdown_rss_kib"])
    if type(row["peak_rss_kib"]) is not int or row["peak_rss_kib"] != peak:
        raise ValueError(f"{arm} peak RSS: expected {peak}, observed {row['peak_rss_kib']!r}")
    if row["parity"] != "passed" or len(row["events"]) != offers:
        raise ValueError(f"{arm}: expected passed parity and {offers} offers, "
                         f"observed {row['parity']!r} and {len(row['events'])}")
    for name, result in zip(opened, row["opens"], strict=True):
        times = result["open_ms"], result["through_navigation_ms"]
        if (result["project"] != name or any(type(t) not in (int, float) or not isfinite(t) for t in times)
                or not 0 < times[0] < times[1]):
            raise ValueError("invalid opening")


def summarize(rounds, root, check_event):
    for order, group in zip(editor_pairs.orders(len(rounds)), rounds, strict=True):
        if tuple(group) != order:
            raise ValueError("unbalanced rotation")
        for arm, row in group.items():
            validate(row, root, arm, check_event)
    # Pair like-for-like openings within each round. Keep first, reopened
    # and over-capacity work separate so one cannot hide a fallback cost.
    summary = {}
    for label, region in (("initial", slice(0, 3)), ("reopened", slice(3, -1)), ("full", slice(-1, None))):
        for metric in ("open_ms", "through_navigation_ms"):
            summary[label + "_" + metric] = [
                {arm: median(item[metric] for item in row["opens"][region]) for arm, row in group.items()}
                for group in rounds]
    for metric in ("peak_rss_kib", "reused"):
        summary[metric] = [
            {arm: row[metric] if metric == "peak_rss_kib" else sum(len(e["reused"]) for e in row["events"])
             for arm, row in group.items()} for group in rounds]
    return summary


def report(summary):
    print("\n### Sustained rotation")
    print("Three cycles, two resident slots, then one extra open at capacity and full close.")
    print("Times use the median within each phase per server. RSS is the process high-water mark.")
    print("| Stage | Base | Candidate | Control | Paired candidate/base |")
    print("| --- | ---: | ---: | ---: | ---: |")
    for key, rows in summary.items():
        values = " | ".join(f"{median(r[a] for r in rows):.2f}" for a in editor_pairs.ARMS)
        ratio = (f"{median(r['candidate'] / r['base'] for r in rows):.3f}"
                 if all(r["base"] for r in rows) else "—")
        print(f"| {key} | {values} | {ratio} |")
