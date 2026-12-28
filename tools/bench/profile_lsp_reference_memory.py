"""Measure live Python allocations after editor navigation and document close.

Run with --output outputs/reference-memory.json. Replay the navigation workload
in fresh processes on the same checkout, changing only the unopened importer
store limit. tracemalloc includes the driver and server, excludes allocations
before the replay, and measures neither RSS nor peak memory. Ignore timings
while tracing. Check that the first cross-document lookup retains one
importer, edits reuse that store, and closing the dependency evicts it.
After closing the edited file, main.crk remains open.
"""
import argparse
import gc
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crank_lang.tooling.lsp_server import uri_from_path
from tools.bench.benchmark_lsp import PROJECTS, ROOT
from tools.bench.profile_lsp_navigation import NavigationServer, profile_project, verify_locations


class MemoryServer(NavigationServer):
    def retained(self):
        gc.collect()
        live = tracemalloc.get_traced_memory()[0]
        held = self.reference_stores.held
        if len(held) > 1 or held.keys() & self.scanned.keys():
            raise AssertionError("expected one slot and no duplicate ordinary importer")
        # Record plain values only. Retaining a store here would keep it alive after close.
        path = next(iter(held), None)
        return {"bytes": live, "importers": len(held), "ordinary_entries": len(self.scanned),
                "importer": Path(path).relative_to(self.workload).as_posix() if path else None,
                "store_turn": held[path][0].turn if path else 0}

    def measure(self, method, params):
        result, report = super().measure(method, params)
        if method == "textDocument/references":
            report["retained"] = self.retained()
        return result, report


def replay(workload, edited, anchor, enabled):
    server = MemoryServer(workload)
    if not enabled:
        server.reference_stores.limit = 0
    tracemalloc.start()
    try:
        profile = profile_project(workload, edited, anchor, server_factory=lambda _: server, unchanged_samples=1)
        server.handle({"method": "textDocument/didClose", "params": {
            "textDocument": {"uri": uri_from_path(workload / edited)}}})
        closed = server.retained()
    finally:
        tracemalloc.stop()
    if closed["importers"]:
        raise AssertionError("an importer survived document close")
    return {"profile": profile, "closed": closed}


def compare(name, disabled, enabled):
    verify_locations({name: enabled["profile"]}, {name: disabled["profile"]})
    samples = {}
    for mode, run in (("disabled", disabled), ("enabled", enabled)):
        profile = run["profile"]
        stages = {"open": profile["open"], "edit 1": profile["first_valid_edit"]}
        stages.update((f"edit {i}", stage) for i, stage in enumerate(profile["repeated_valid_edits"], 2))
        stages["unchanged"] = profile["unchanged"]
        samples[mode] = {label: stage["references"]["retained"] for label, stage in stages.items()}
        samples[mode]["closed"] = run["closed"]
        previous_turn = 0
        for label, sample in samples[mode].items():
            expected = int(mode == "enabled" and label != "closed")
            if sample["importers"] != expected:
                raise AssertionError(f"{name} {mode} {label} expected {expected} retained importers")
            if not expected:
                continue
            path = sample["importer"]
            if not path or path != samples[mode]["open"]["importer"] or sample["store_turn"] <= previous_turn:
                raise AssertionError(f"{name} {label} did not reuse the initial importer store")
            previous_turn = sample["store_turn"]
            references = stages[label]["references"]
            if path in references["workspace_entries"] or references["module_analysis"]["answers"] != 1:
                raise AssertionError(f"{name} {label} expected a single module answer without an ordinary rescan")
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.worker:
        mode, path = args.worker
        workload = Path(path)
        run = replay(workload, *PROJECTS[workload.name], enabled=mode == "enabled")
        args.output.write_text(json.dumps(run), encoding="utf-8")
        return

    projects = {}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        for name in ("formatter", "kv"):  # The two workloads with an affected unopened importer.
            shutil.copytree(ROOT / "applications" / name, root / name)
            runs = {}
            for mode in ("disabled", "enabled"):
                target = root / f"{mode}.json"
                subprocess.run([sys.executable, __file__, "--worker", mode, str(root / name),
                                "--output", str(target)], check=True)
                runs[mode] = json.loads(target.read_text(encoding="utf-8"))
            projects[name] = compare(name, **runs)

    report = {"format": "crank.lsp-reference-memory.v1", "projects": projects}
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("\n### Live Python allocations after collection (MiB)\n")
    print("Both runs use the candidate. Only the unopened importer store changes. "
          "All locations matched. The enabled run reused a single importer from the first lookup "
          "through the last unchanged query. Closing the edited file released that slot "
          "and left main.crk open.\n")
    print("| Project | Stage | Disabled | Enabled | Difference |")
    print("| --- | --- | ---: | ---: | ---: |")
    for name, samples in projects.items():
        for label, before in samples["disabled"].items():
            off = before["bytes"] / 2**20
            on = samples["enabled"][label]["bytes"] / 2**20
            print(f"| {name} | {label} | {off:.2f} | {on:.2f} | {on - off:+.2f} |")


if __name__ == "__main__":
    main()
