"""Measure live Python allocations after editor navigation and document close.

Run with --output outputs/reference-memory.json. Replay the navigation workload
in fresh processes on the same checkout, changing only the unopened importer
store limit. tracemalloc includes the driver and server, excludes allocations
before the replay, and measures neither RSS nor peak memory. Ignore timings
while tracing. Check that the first cross-document lookup retains one
importer, edits reuse that store, and closing the dependency evicts it.
After closing the edited file, main.crk remains open. Pass --reopens 5
to repeat open, navigation and close on the original dependency five
times in the same server, then measure again with all documents closed.
Compare like-for-like reopen samples. The initial close follows moving
edits and the final one closes main.crk, so exclude both from growth.
"""
import argparse
from array import array
import gc
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tracemalloc
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crank_lang.tooling.lsp_server import uri_from_path
from tools.bench.benchmark_lsp import NAVIGATION, PROJECTS, ROOT, open_document
from tools.bench.profile_lsp_navigation import NavigationServer, profile_project, verify_locations


class MemoryServer(NavigationServer):
    repeat = False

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
            if self.repeat:
                self.navigation = params
            report["retained"] = self.retained()
        return result, report


def _reopen(server, uri, text, opened, enabled):
    server.notify("textDocument/didOpen", open_document(uri, text))
    for method in NAVIGATION:
        result = server.handle({"method": method, "params": server.navigation})
        request = method.split("/")[-1]
        if server.locations(result) != opened[request]["locations"]:
            raise ValueError(f"{request} locations changed after reopening")
    if len(server.reference_stores.held) != int(enabled):
        raise AssertionError("unexpected importer count after reopening")
    server.handle({"method": "textDocument/didClose", "params": {"textDocument": {"uri": uri}}})


def _verify_closed(server, remaining):
    if set(server.documents) != remaining or server.reference_stores.held:
        raise AssertionError("unexpected document or importer after close")
    # Inspect the keys only. Reading analysis values can force deferred work.
    for entries in (server.stores.held, server.analyses, server.last_good, server.published):
        if entries.keys() - remaining:
            raise AssertionError("a closed entry retained its analysis, diagnostics or store")


def _cycles(server, edited, opened, enabled, samples):
    path = server.workload / edited
    uri, text = uri_from_path(path), path.read_text()
    main = server.workload / "main.crk"
    _verify_closed(server, {str(main)})
    for index in range(len(samples)):
        _reopen(server, uri, text, opened, enabled)
        _verify_closed(server, {str(main)})
        # No request reports or copies of the output stream accumulate here.
        samples[index] = server.retained()["bytes"]
    server.handle({"method": "textDocument/didClose", "params": {
        "textDocument": {"uri": uri_from_path(main)}}})
    _verify_closed(server, set())


def replay(workload, edited, anchor, enabled, *, reopens=0):
    server = MemoryServer(workload)
    if not enabled:
        server.reference_stores.limit = 0
    if reopens < 0:
        raise ValueError("reopens must be nonnegative")
    # Keep the sample buffer outside tracing. BytesIO would accumulate every
    # outgoing notification, making a healthy server look like it leaks.
    samples = array("Q", [0]) * reopens
    if reopens:
        server.repeat = True
        server.output = SimpleNamespace(write=len, flush=lambda: None)
    tracemalloc.start()
    try:
        profile = profile_project(workload, edited, anchor, server_factory=lambda _: server, unchanged_samples=1)
        server.handle({"method": "textDocument/didClose", "params": {
            "textDocument": {"uri": uri_from_path(workload / edited)}}})
        closed = server.retained()
        if closed["importers"]:
            raise AssertionError("an importer survived document close")
        if reopens:
            _cycles(server, edited, profile["open"], enabled, samples)
            final = server.retained()
    finally:
        tracemalloc.stop()
    run = {"profile": profile, "closed": closed}
    if reopens:
        run["cycles"] = {"after_close_bytes": list(samples), "all_closed": final,
                         "last_minus_first_bytes": samples[-1] - samples[0]}
    return run


def _validate_cycles(label, cycles, count):
    samples = cycles["after_close_bytes"]
    final = cycles["all_closed"]
    if len(samples) != count:
        raise ValueError(f"{label} expected {count} dependency close samples")
    if any(type(size) is not int or size < 0 for size in (*samples, final["bytes"])):
        raise ValueError(f"{label} invalid live bytes after close")
    if cycles["last_minus_first_bytes"] != samples[-1] - samples[0]:
        raise ValueError(f"{label} inconsistent change across dependency closes")
    if final["importers"] or final["importer"] is not None or final["store_turn"]:
        raise ValueError(f"{label} retained an importer after final close")


def compare(name, disabled, enabled, *, reopens=0):
    verify_locations({name: enabled["profile"]}, {name: disabled["profile"]})
    samples = {}
    for mode, run in (("disabled", disabled), ("enabled", enabled)):
        if reopens:
            _validate_cycles(f"{name} {mode}", run["cycles"], reopens)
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
    parser.add_argument("--reopens", type=int, default=0,
                        help="additional dependency open/navigation/close cycles per server")
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.reopens < 0:
        parser.error("--reopens must be nonnegative")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.worker:
        mode, path = args.worker
        workload = Path(path)
        run = replay(workload, *PROJECTS[workload.name], enabled=mode == "enabled", reopens=args.reopens)
        args.output.write_text(json.dumps(run), encoding="utf-8")
        return

    projects, cycles = {}, {}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        for name in ("formatter", "kv"):  # The two workloads with an affected unopened importer.
            shutil.copytree(ROOT / "applications" / name, root / name)
            runs = {}
            for mode in ("disabled", "enabled"):
                target = root / f"{mode}.json"
                subprocess.run([sys.executable, __file__, "--worker", mode, str(root / name),
                                "--reopens", str(args.reopens), "--output", str(target)], check=True)
                runs[mode] = json.loads(target.read_text(encoding="utf-8"))
            projects[name] = compare(name, **runs, reopens=args.reopens)
            if args.reopens:
                cycles[name] = {mode: run["cycles"] for mode, run in runs.items()}

    report = {"format": "crank.lsp-reference-memory.v1", "projects": projects}
    if cycles:
        report["reopens"] = cycles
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

    if cycles:
        print(f"\nAfter the initial edit and close, {args.reopens} more dependency closes leave main.crk open. "
              "The change compares the last and first of these additional closes. "
              "All closed includes the server and reporting objects after collection.\n")
        print("| Project | Store | First close (bytes) | Last close (bytes) | Change (bytes) | All closed (bytes) |")
        print("| --- | --- | ---: | ---: | ---: | ---: |")
        for name, modes in cycles.items():
            for mode, result in modes.items():
                samples = result["after_close_bytes"]
                print(f"| {name} | {mode} | {samples[0]} | {samples[-1]} | "
                      f"{result['last_minus_first_bytes']:+d} | {result['all_closed']['bytes']} |")


if __name__ == "__main__":
    main()
