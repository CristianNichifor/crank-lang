"""Opt-in fresh-process editor summary trial. No server setting or permanent cache."""
import argparse
from functools import partial
import json
from math import isclose, isfinite
import os
from pathlib import Path
import shutil
from statistics import median
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.tooling import lsp_server
from tools.bench import benchmark_lsp as bench, editor_pairs, editor_restart
from tools.bench.profile_lsp_opener import peak_rss_kib

ARMS = {"base": "ordinary", "candidate": "restart", "control": "control"}
STATUSES = {"empty": ("saved", "miss"), "ordinary": ("ordinary",),
            "restart": ("hit", "miss"), "control": ("hit", "miss")}


def _stats_path(folder, arm):
    # The restart arm must never replace the seed named restart.json.
    return folder / f"stats-{arm}.json"


def serve(folder, arm):
    if arm not in STATUSES: raise ValueError(f"unknown arm {arm}")
    # Both readers share the seed's private key and immutable summary.
    os.environ["XDG_CACHE_HOME"] = str(folder / "user")
    run, stats = lsp_server.run, {"status": "ordinary"}

    def trial(server, inbox):
        if arm == "ordinary":
            return run(server, inbox)
        with editor_restart.installed(server, folder, stats, publish=arm == "empty"):
            return run(server, inbox)

    with patch.object(lsp_server, "run", trial):
        status = lsp_server.serve()
    stats["peak_rss_kib"] = peak_rss_kib()
    _stats_path(folder, arm).write_text(json.dumps(stats))
    return status


def session(inputs, folder, arm, references_first):
    command = [sys.executable, str(Path(__file__).resolve()), "--serve", str(folder), arm]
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


def compare(samples):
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
            projects[name] = dict(rounds=rounds, summary=summarize(rounds))
    return dict(format="crank.editor-restart-trial.v1", samples=samples, projects=projects,
                targets_ms=editor_pairs.TARGETS, compiler=editor_restart._compiler(),
                limits=dict(bytes=editor_restart.MAX_BYTES, modules=editor_restart.MAX_MODULES,
                            spans=editor_restart.MAX_SPANS, table=editor_restart.MAX_TABLE))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = compare(args.samples)
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    for name, project in data["projects"].items():
        for arm, summary in project["summary"].items():
            print(name, arm, "open_ms", summary["timings"]["open_ms"], "hits", summary["hits"],
                  "writes", summary["writes"], "misses", summary["misses"])


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--serve":
        raise SystemExit(serve(Path(sys.argv[2]), sys.argv[3]))
    main()
