"""Compare default editor opening against disabling its initial store on the same revision.

    python3 tools/bench/profile_lsp_opener.py --output outputs/lsp-cold.json

Each arm gets a fresh Python process and identical buffers on the same project
copy. Only server handling is timed. The first open includes diagnostics, the
second opens a dependency, and a semantic edit precedes both navigation queries.
These single observations are for attribution, not an acceptance threshold.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing
from pathlib import Path
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crank_lang.tooling.lsp_server import LineIndex, read_message, uri_from_path
from tools.bench.benchmark_lsp import (
    NAVIGATION, PROJECTS, ROOT, active_diagnostics, fresh_answers, open_document,
    remember_diagnostics, semantic_source,
)
from tools.bench.profile_lsp_navigation import NavigationServer


def opening_server(arm, root):
    server = NavigationServer(root)
    if arm == "baseline":
        server.initial_store = False
    elif arm != "open_store":
        raise ValueError(f"unknown opening policy {arm}")
    elif server.initial_store is not True:
        raise AssertionError("the candidate must use the enabled production default")
    return server


def opening_path(arm, timing):
    attempted = "main.crk" in timing["diagnostic_starts"]
    # A store may complete with diagnostics and still be discarded in
    # favour of the ordinary analysis. Only the initial document is open.
    checked = "main.crk" in timing["diagnostic_rechecks"]
    held = timing["retained"]["open"]["stores"]
    if arm == "baseline" and (attempted or checked or held):
        raise AssertionError("disabled initial store was used")
    if arm == "open_store" and not attempted:
        raise AssertionError("eligible entry store was never attempted")
    if attempted:
        return "store" if checked and held else "fallback"
    return "ordinary"


def retained(server):
    """Count resident module slots, including separate copies across importers."""
    result = {}
    for kind, stores in (("open", server.stores), ("references", server.reference_stores)):
        if len(stores.held) > stores.limit:
            raise AssertionError(f"{kind} stores exceeded their limit")
        result[kind] = {"limit": stores.limit, "stores": len(stores.held),
                        "modules": sum(len(store.modules) for store, _ in stores.held.values())}
    return result


def peak_rss_kib():
    # Linux's process high-water mark excludes the launching parent's peak.
    if sys.platform == "linux":
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    if sys.platform == "darwin":
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    return None


def replay(arm, root, initialize, entry, imported, changed, navigation, expected):
    server = opening_server(arm, root)
    server.handle({"method": "initialize", "params": initialize})
    stages = {}

    def diagnostics(uri=None):
        server.output.seek(0)
        published = {}
        for message in iter(lambda: read_message(server.output), None):
            remember_diagnostics(message, published)
        server.output.seek(0)
        server.output.truncate()
        if (uri and uri not in published) or active_diagnostics(published):
            raise AssertionError(f"{root.name} {arm} missing or unexpected diagnostics")

    for label, document in (("entry", entry), ("dependency", imported)):
        stages[label] = server.notify("textDocument/didOpen", document)
        diagnostics(document["textDocument"]["uri"])
        stages[label]["retained"] = retained(server)
    uri = imported["textDocument"]["uri"]
    stages["edit"] = server.notify("textDocument/didChange", {
        "textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": changed}]})
    diagnostics(uri)
    stages["edit"]["retained"] = retained(server)
    for method in NAVIGATION:
        result, timing = server.measure(method, navigation)
        if result != expected[method]:
            raise AssertionError(f"{root.name} {arm} {method} differs from fresh analysis")
        diagnostics()
        timing["retained"] = retained(server)
        stages[method.split("/")[-1]] = timing

    initial = opening_path(arm, stages["entry"])
    opened = stages["entry"]["total_ms"] + stages["dependency"]["total_ms"]
    edit = stages["edit"]["total_ms"]
    queries = stages["definition"]["total_ms"] + stages["references"]["total_ms"]
    return {"entry_path": initial, "parity": "passed", "peak_rss_kib": peak_rss_kib(),
            "open_ms": opened, "edit_ms": edit, "navigation_ms": queries,
            "total_ms": opened + edit + queries, "stages": stages}


def isolated(*args):
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        return pool.submit(replay, *args).result()


def compare(root, edited_name, anchor):
    main, edited = root / "main.crk", root / edited_name
    source, original = main.read_text(), edited.read_text()
    changed = semantic_source(root.name, original)
    entry, imported = open_document(uri_from_path(main), source), open_document(uri_from_path(edited), original)
    initialize = {"processId": None, "rootUri": uri_from_path(root),
                  "capabilities": {"textDocument": {"publishDiagnostics": {"relatedInformation": True}}}}
    navigation = {"textDocument": {"uri": uri_from_path(main)},
                  "position": LineIndex(source).position(source.index(anchor) + anchor.rindex(".") + 1, "utf-16"),
                  "context": {"includeDeclaration": True}}
    diagnostics, expected = fresh_answers(initialize, (entry, open_document(uri_from_path(edited), changed)), navigation)
    definitions, references = (expected[method] for method in NAVIGATION)
    if (diagnostics or not definitions or definitions[0]["uri"] != uri_from_path(edited)
            or not references or definitions[0] not in references
            or not any(site["uri"] == uri_from_path(main) for site in references)):
        raise AssertionError(f"{root.name} invalid semantic edit oracle")
    rows = {arm: isolated(arm, root, initialize, entry, imported, changed, navigation, expected)
            for arm in ("baseline", "open_store")}
    rows["delta_ms"] = {key: rows["open_store"][key] - rows["baseline"][key]
                        for key in ("open_ms", "edit_ms", "navigation_ms", "total_ms")}
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    projects = {}
    with tempfile.TemporaryDirectory() as directory:
        for name, (edited, anchor) in PROJECTS.items():
            root = Path(directory).resolve() / name
            shutil.copytree(ROOT / "applications" / name, root)
            projects[name] = compare(root, edited, anchor)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    report = {"format": "crank.lsp-opener.v1", "projects": projects,
              "policies": {"baseline": "disabled", "open_store": "production default"}}
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("### Initial editor store on the candidate revision\n")
    print("The control disables the initial store. The default uses the production opening policy. "
          "Each runs once in a fresh process. Times in ms cover both opens, the edit, definition and references. "
          "Definition runs first and can warm references. Peak RSS covers the process. Diagnostics were empty and edited locations matched fresh analysis.\n")
    print("| Project | Policy | Entry path | Open | Edit | Definition | References | Navigation | Total | Peak KiB |")
    print("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, rows in projects.items():
        for arm in ("baseline", "open_store"):
            row = rows[arm]
            policy = report["policies"][arm]
            print(f"| {name} | {policy} | {row['entry_path']} | {row['open_ms']:.2f} | {row['edit_ms']:.2f} | "
                  f"{row['stages']['definition']['total_ms']:.2f} | {row['stages']['references']['total_ms']:.2f} | "
                  f"{row['navigation_ms']:.2f} | {row['total_ms']:.2f} | {row['peak_rss_kib'] or '—'} |")


if __name__ == "__main__":
    main()
