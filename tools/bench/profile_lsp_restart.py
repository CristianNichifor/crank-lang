"""Opt-in fresh-process editor summary trial. No server setting or permanent cache."""
import argparse
from contextlib import contextmanager, nullcontext
from functools import partial
import json
from math import isclose, isfinite
import os
from pathlib import Path
import shutil
from statistics import median
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.tooling import lsp_server
from tools.bench import benchmark_lsp as bench, editor_pairs, editor_restart
from tools.bench.profile_lsp_opener import peak_rss_kib

ARMS = {"base": "ordinary", "candidate": "restart", "control": "control"}
STATUSES = {"selective": ("partial", "miss"), "partial": ("hit", "partial", "miss"), "empty": ("saved", "miss"), "ordinary": ("ordinary",),
            "restart": ("hit", "miss"), "control": ("hit", "miss")}


def _stats_path(folder, arm):
    # The restart arm must never replace the seed named restart.json.
    return folder / f"stats-{arm}.json"


@contextmanager
def trace_navigation(stats):
    """Observe the first two lookups after the edit, in a separate process."""
    from crank_lang.tooling.lsp_index import IndexStore

    rows = stats["lookups"] = []
    handle, check = lsp_server.Server.handle, IndexStore._recheck
    active = None

    def request(server, message):
        nonlocal active
        method = message.get("method")
        if method not in bench.NAVIGATION or len(rows) == 2:
            return handle(server, message)
        cache = server.parse_cache
        hits, misses = cache.store_hits, cache.store_misses
        active = {"method": method, "rechecks": []}
        rows.append(active)
        start = perf_counter_ns()
        try:
            return handle(server, message)
        finally:
            active.update(handler_ms=(perf_counter_ns() - start) / 1e6,
                          store_hits=cache.store_hits - hits, store_misses=cache.store_misses - misses)
            active = None

    def recheck(index, store, path, *args, **kwargs):
        if active is None:
            return check(index, store, path, *args, **kwargs)
        start = perf_counter_ns()
        try:
            return check(index, store, path, *args, **kwargs)
        finally:
            elapsed = (perf_counter_ns() - start) / 1e6
            active["rechecks"].append({"module": str(path), "ms": elapsed})

    with patch.object(lsp_server.Server, "handle", request), patch.object(IndexStore, "_recheck", recheck):
        yield


def serve(folder, arm, *, profile=False):
    if arm not in STATUSES: raise ValueError(f"unknown arm {arm}")
    # Both readers share the seed's private key and immutable summary.
    os.environ["XDG_CACHE_HOME"] = str(folder / "user")
    run, stats = lsp_server.run, {"status": "ordinary"}

    def trial(server, inbox):
        if arm == "ordinary":
            return run(server, inbox)
        with editor_restart.installed(server, folder, stats, publish=arm == "empty",
                                      partial=arm == "partial", selective=arm == "selective"):
            return run(server, inbox)

    with patch.object(lsp_server, "run", trial), trace_navigation(stats) if profile else nullcontext():
        status = lsp_server.serve()
    stats["peak_rss_kib"] = peak_rss_kib()
    _stats_path(folder, arm).write_text(json.dumps(stats))
    return status


def session(inputs, folder, arm, references_first, *, profile=False):
    mode = "--trace" if profile else "--serve"
    command = [sys.executable, str(Path(__file__).resolve()), mode, str(folder), arm]
    factory = partial(bench.Client, cwd=bench.ROOT, command=command)
    row = bench.edit_before_navigation(*inputs, timeout=60, client_factory=factory,
                                       references_first=references_first, undo=True, opening_detail=True)
    order = bench.NAVIGATION[::-1] if references_first else bench.NAVIGATION
    *_, total = bench._cold_timings(arm, row, "restart", split=True, order=order)
    return dict(row, through_navigation_ms=total, trial=json.loads(_stats_path(folder, arm).read_text()))


def summarize(rounds):
    # Never discard fallbacks from the user-visible timings or count them as hits.
    for group in rounds:
        seed = group["empty"]["trial"]
        for arm in ("restart", "control"):
            observed = group[arm]["trial"]
            if observed["status"] == "hit" and (seed["status"] != "saved" or
                    (seed["bytes"], seed["modules"]) != (observed["bytes"], observed["modules"])):
                raise ValueError(f"{arm}: restore does not match the seed")
    result = {}
    for arm in ("empty", *ARMS.values()):
        rows = [group[arm] for group in rounds]
        stats = [row["trial"] for row in rows]
        for trial in stats:
            status = trial["status"]
            if status not in STATUSES[arm]:
                raise ValueError(f"{arm}: unexpected status {status}")
            if status == "hit" and (trial["rechecked"] != 0 or trial["bytes"] <= 0 or trial["modules"] <= 0):
                raise ValueError(f"{arm}: inconsistent restore")
        for row in rows:
            if not isclose(row["open_entry_ms"] + row["open_import_ms"], row["open_ms"],
                           rel_tol=0, abs_tol=.0010001):
                raise ValueError(f"{arm}: inconsistent opening timings")
        timings = {}
        for stage in (*editor_pairs.STAGES, "through_navigation_ms", "definition_ms", "references_ms"):
            values = [row[stage] for row in rows]
            if any(type(value) not in (int, float) or not isfinite(value) or value < 0 for value in values):
                raise ValueError(f"{arm}: invalid {stage}")
            timings[stage] = dict(median=median(values), maximum=max(values))
            if stage in editor_pairs.TARGETS:
                timings[stage]["within_target"] = sum(v <= editor_pairs.TARGETS[stage] for v in values)
        result[arm] = dict(timings=timings, hits=sum(t["status"] == "hit" for t in stats),
                           writes=sum(t["status"] == "saved" for t in stats),
                           misses=sum(t["status"] == "miss" for t in stats))
    return result


def split_navigation(rounds):
    """Separate the two protocol orders before aggregating, retaining misses."""
    result = {}
    for i, group in enumerate(rounds):
        order = bench.NAVIGATION[::-1] if i % 2 else bench.NAVIGATION
        for arm, row in group.items():
            bench._cold_timings(arm, row, "navigation order", split=True, order=order)
    for i, method in enumerate(bench.NAVIGATION):
        selected = rounds[i::2]
        if not selected:
            raise ValueError("both navigation orders are required")
        result[method] = summarize(selected)
    return result


def lookup_costs(row, first):
    order = bench.NAVIGATION if first == bench.NAVIGATION[0] else bench.NAVIGATION[::-1]
    bench._cold_timings("profile", row, "lookup", split=True, order=order)
    lookups = row["trial"]["lookups"]
    if [lookup["method"] for lookup in lookups] != list(order):
        raise ValueError("trace does not match navigation order")
    result = []
    for lookup in lookups:
        rechecks = lookup["rechecks"]
        if any(type(lookup[key]) is not int or lookup[key] < 0 for key in ("store_hits", "store_misses")):
            raise ValueError("invalid store counters")
        times = [lookup["handler_ms"], *(item["ms"] for item in rechecks)]
        if any(type(t) not in (int, float) or not isfinite(t) or t < 0 for t in times):
            raise ValueError("invalid lookup time")
        result.append(dict(calls=len(rechecks), ms=sum(times[1:]), handler_ms=times[0],
                           hits=lookup["store_hits"], misses=lookup["store_misses"]))
    return result


PRIVATE_ARMS = ("ordinary", "restart", "partial", "selective")


def _private_session(folder, arm, initialize, entry, imported, query, expected):
    command = [sys.executable, str(Path(__file__).resolve()), "--serve", str(folder), arm]
    client = bench.Client(cwd=bench.ROOT, timeout=60, command=command)
    try:
        started = bench.start_project(client, initialize, entry, imported, preview=True)
        nav = bench.require_parity(client, query, expected, "changed dependency")
        if client.close(): raise AssertionError("private restart server failed")
    finally:
        client.stop()
    return dict(started, navigation_ms=nav * 1000, parity="passed",
                trial=json.loads(_stats_path(folder, arm).read_text()))


def private_summary(name, rounds, seed):
    """Treat every fallback as a measured result. A stale exact hit is a fault."""
    dependency = bench.PROJECTS[name][0]
    if len(rounds) != len(PRIVATE_ARMS): raise ValueError("incomplete private restart rounds")
    for n, group in enumerate(rounds):
        if tuple(group) != PRIVATE_ARMS[n:] + PRIVATE_ARMS[:n]:
            raise ValueError("invalid private restart rotation")
        for arm, row in group.items():
            trial = row["trial"]
            status = trial["status"]
            if (row["parity"] != "passed" or status not in STATUSES[arm] or status == "hit"
                    or any(not isfinite(row[key]) or row[key] <= 0 for key in ("open_ms", "navigation_ms"))):
                raise ValueError(f"{name}: invalid private restart result")
            if status == "partial":
                expected = [dependency, "main.crk"]
                if arm == "selective" and trial["rechecked"] == 1: expected = [dependency]
                if (seed["status"] != "saved" or trial["bytes"] != seed["bytes"] or trial["bytes"] <= 0
                        or trial["modules"] != seed["modules"] or trial["modules"] <= 2
                        or trial["rechecked"] != len(expected) or trial["checked_files"] != expected):
                    raise ValueError(f"{name}: private rechecks do not match seed")
                # Older raw trials predate the per-module counters.
                if "module_check_ms" not in trial: continue
                times = trial["module_check_ms"]
                if (set(times) != set(trial["checked_files"])
                        or any(not isfinite(ms) or ms < 0 for ms in times.values())
                        or not sum(times.values()) <= trial["validate_ms"] <= trial["read_ms"]):
                    raise ValueError(f"{name}: invalid private check times")
            elif status == "miss" and "modules" in trial and trial["modules"] != trial["rechecked"]:
                raise ValueError(f"{name}: fallback did not recheck the full graph")
    result = {}
    for arm in PRIVATE_ARMS:
        rows = [group[arm] for group in rounds]
        elapsed = [row["open_ms"] + row["navigation_ms"] for row in rows]
        result[arm] = dict(partial=sum(row["trial"]["status"] == "partial" for row in rows),
                           provider_only=sum(row["trial"]["status"] == "partial" and row["trial"]["rechecked"] == 1
                                             for row in rows),
                           misses=sum(row["trial"]["status"] == "miss" for row in rows),
                           open_ms=median(row["open_ms"] for row in rows),
                           navigation_ms=median(row["navigation_ms"] for row in rows),
                           through_navigation_ms=median(elapsed), maximum_ms=max(elapsed))
    return result


def private_replay(root, folder, inputs, seed, seed_stats):
    """Move the target on disk between processes and build a separate whole-analysis oracle."""
    initialize, entry, imported, edit, query, previous = inputs
    path = root / bench.PROJECTS[root.name][0]
    original = path.read_bytes()
    record = folder / "restart.json"
    changed = bench.open_document(imported["textDocument"]["uri"], "\n" + edit)
    rounds = []
    try:
        path.write_text(changed["textDocument"]["text"], encoding="utf-8", newline="")
        expected = bench.fresh_answers(initialize, (entry, changed), query)
        definition, references = bench.NAVIGATION
        targets = expected[1][definition]
        if (expected[0] or not targets or targets == previous[1][definition]
                or targets[0]["uri"] != changed["textDocument"]["uri"]
                or targets[0] not in expected[1][references]
                or expected != bench.fresh_answers(initialize, (entry,), query)):
            raise AssertionError(f"{root.name}: stale or inconsistent private edit oracle")
        for n in range(len(PRIVATE_ARMS)):
            group = {}
            for arm in PRIVATE_ARMS[n:] + PRIVATE_ARMS[:n]:
                group[arm] = _private_session(folder, arm, initialize, entry, changed, query, expected)
                if (record.read_bytes() if record.exists() else None) != seed:
                    raise ValueError("private restart changed the original record")
            rounds.append(group)
    finally:
        path.write_bytes(original)
    return dict(rounds=rounds, summary=private_summary(root.name, rounds, seed_stats))


def compare(samples, *, profile_navigation=False):
    schedule = editor_pairs.orders(samples)
    projects = {}
    with tempfile.TemporaryDirectory() as directory:
        for name in bench.PROJECTS:
            root = Path(directory).resolve() / name
            shutil.copytree(bench.ROOT / "applications" / name, root)
            inputs = editor_pairs.oracle(root)
            rounds = []
            for index, order in enumerate(schedule):
                folder = root.parent / f"{name}-{index}"
                folder.mkdir(mode=0o700)
                arms = ["empty", *(ARMS[key] for key in order)]
                group = {}
                for arm in arms:
                    group[arm] = session(inputs, folder, arm, bool(index % 2))
                    # Check after each process has exited, outside opening timings.
                    record = folder / "restart.json"
                    if arm == "empty":
                        seed = record.read_bytes() if record.exists() else None
                    elif (record.read_bytes() if record.exists() else None) != seed:
                        raise ValueError(f"{name}: {arm} changed the shared record")
                rounds.append(group)
            project = projects[name] = dict(rounds=rounds, summary=summarize(rounds),
                                            by_first_request=split_navigation(rounds))
            if profile_navigation:
                # Replay the last immutable record separately from all timing samples.
                traces = project["profiles"] = {}
                for first in bench.NAVIGATION:
                    traces[first] = {}
                    for arm in ("ordinary", "restart"):
                        row = session(inputs, folder, arm, first == bench.NAVIGATION[1], profile=True)
                        if (record.read_bytes() if record.exists() else None) != seed:
                            raise ValueError(f"{name}: {arm} trace changed the shared record")
                        lookup_costs(row, first)
                        traces[first][arm] = row
                project["private_edit"] = private_replay(root, folder, inputs, seed, rounds[-1]["empty"]["trial"])
    return dict(format="crank.editor-restart-trial.v1", samples=samples, projects=projects,
                targets_ms=editor_pairs.TARGETS, compiler=editor_restart._compiler(),
                limits=dict(bytes=editor_restart.MAX_BYTES, modules=editor_restart.MAX_MODULES,
                            spans=editor_restart.MAX_SPANS, table=editor_restart.MAX_TABLE))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profile-navigation", action="store_true",
                        help="trace both orders and replay a private disk edit after the timed rounds")
    args = parser.parse_args()
    data = compare(args.samples, profile_navigation=args.profile_navigation)
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    for name, project in data["projects"].items():
        for arm, summary in project["summary"].items():
            print(name, arm, "open_ms", summary["timings"]["open_ms"], "hits", summary["hits"],
                  "writes", summary["writes"], "misses", summary["misses"])


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] in ("--serve", "--trace"):
        raise SystemExit(serve(Path(sys.argv[2]), sys.argv[3], profile=sys.argv[1] == "--trace"))
    main()
