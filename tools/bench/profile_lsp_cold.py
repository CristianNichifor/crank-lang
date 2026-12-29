"""Attribute the formatter's first edit, definition and references in a separate server.

Replay the paired workload once per checkout without warming navigation. The
instrumented times exclude transport and must stay out of latency samples.
"""
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from crank_lang.tooling.lsp_server import read_message
from tools.bench.benchmark_lsp import NAVIGATION, active_diagnostics, remember_diagnostics
from tools.bench.profile_lsp_navigation import NavigationServer


def profile(workload, initialize, entry, imported, moved, navigation, expected):
    server = NavigationServer(workload)
    server.handle({"method": "initialize", "params": initialize})
    for document in (entry, imported):
        server.handle({"method": "textDocument/didOpen", "params": document})

    # Only the change may satisfy the diagnostic check below.
    server.output.seek(0)
    server.output.truncate()
    original = server._update_diagnostics
    entries = {}

    def timed(path, *args, **kwargs):
        name = Path(path).relative_to(workload).as_posix()
        start = perf_counter_ns()
        original(path, *args, **kwargs)
        entries[name] = entries.get(name, 0) + (perf_counter_ns() - start) / 1e6

    uri = imported["textDocument"]["uri"]
    with patch.object(server, "_update_diagnostics", timed):
        edit = server.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": 2},
            "contentChanges": [{"text": moved}],
        })
    edit["entry_ms"] = entries
    diagnostics, answers = expected
    server.output.seek(0)
    published = {}
    for message in iter(lambda: read_message(server.output), None):
        remember_diagnostics(message, published)
    if uri not in published or active_diagnostics(published) != diagnostics:
        raise AssertionError("cold formatter diagnostics differ from fresh analysis")
    report = {"edit": edit}
    for method in NAVIGATION:
        result, timing = server.measure(method, navigation)
        if result != answers[method]:
            raise AssertionError(f"cold formatter {method} differs from fresh analysis")
        report[method.split("/")[-1]] = timing
    return report


def breakdown(report):
    """Disjoint intervals within each stage. The other counters can overlap."""
    edit = report["edit"]
    for path, elapsed in sorted(edit["entry_ms"].items()):
        yield f"Edit — {path}", elapsed
    yield "Edit — other", edit["total_ms"] - sum(edit["entry_ms"].values())
    for method in ("definition", "references"):
        row = report[method]
        for label, elapsed in (
            ("open analysis", row["analysis"]["outside_workspace"]["ms"]),
            ("workspace analysis", row["analysis"]["workspace"]["ms"]),
            ("importer store", row["module_analysis"]["ms"]),
            ("workspace scan", row["workspace_scan_ms"]),
            ("lookup", row["lookup_ms"]),
        ):
            yield f"{method.capitalize()} — {label}", elapsed


def comparison(base, candidate):
    old, new = (dict(breakdown(replay["projects"]["formatter"]["cold_profile"]))
                for replay in (base, candidate))
    for label in dict.fromkeys((*old, *new)):
        yield label, old.get(label, 0), new.get(label, 0)
