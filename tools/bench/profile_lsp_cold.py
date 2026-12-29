"""Attribute the formatter's first edit, definition and references in a separate server.

Replay the paired workload once per checkout without warming navigation. The
instrumented times exclude transport and must stay out of latency samples.
Each open entry lists reused modules and exclusive check time per module.
Cold means no previous module in this store. Other checks distinguish changed
source, changed import targets and invalidation below an unchanged module.
"""
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from crank_lang.tooling.lsp_server import read_message
from crank_lang.tooling.lsp_store import BufferStore
from tools.bench.benchmark_lsp import NAVIGATION, ROOT, active_diagnostics, remember_diagnostics
from tools.bench.profile_lsp_navigation import NavigationServer


def _module_name(path, workload):
    if path.is_relative_to(workload): return path.relative_to(workload).as_posix()
    if path.is_relative_to(ROOT): return "<compiler>/" + path.relative_to(ROOT).as_posix()
    return "<external>/" + path.name


@contextmanager
def trace_checks(workload):
    """Trace only the edit. A cold module is distinct from an invalidated one."""
    stores = {}
    start, check, run = BufferStore._start, BufferStore._check, BufferStore.check_modules
    stack = []

    def record(store):
        entry = store.entry.relative_to(workload).as_posix()
        return stores.setdefault(entry, {"discovery_ms": 0.0, "checks": []})

    def discover(store):
        row = record(store)
        begin = perf_counter_ns()
        try:
            return start(store)
        finally:
            row["discovery_ms"] += (perf_counter_ns() - begin) / 1e6

    def checked(store, path):
        known = store.modules.get(path)
        if known is None: reason = "cold"
        elif known.source != store.texts[path]: reason = "source"
        elif known.targets != store.targets[path][1]: reason = "imports"
        else: reason = "dependency"
        # A check may itself request a dependency. Charge only exclusive
        # time to each module, retaining the caller in the report.
        row = {"module": _module_name(path, workload), "reason": reason}
        if stack: row["caller"] = stack[-1][0]
        record(store)["checks"].append(row)
        stack.append([row["module"], 0])
        begin = perf_counter_ns()
        try:
            return check(store, path)
        finally:
            elapsed = perf_counter_ns() - begin
            row["ms"] = (elapsed - stack.pop()[1]) / 1e6
            if stack: stack[-1][1] += elapsed

    def completed(store):
        result = run(store)
        rechecked = set(store.rechecked)
        record(store)["reused"] = sorted(_module_name(path, workload) for path in store.done
                                          if str(path) not in rechecked)
        return result

    with (patch.object(BufferStore, "_start", discover), patch.object(BufferStore, "_check", checked),
          patch.object(BufferStore, "check_modules", completed)):
        yield stores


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
    with trace_checks(workload) as stores, patch.object(server, "_update_diagnostics", timed):
        edit = server.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": 2},
            "contentChanges": [{"text": moved}],
        })
    edit["entry_ms"] = entries
    edit["stores"] = stores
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
    label = "Literal edit" if report.get("edit_kind") == "literal" else "Edit"
    for path, elapsed in sorted(edit["entry_ms"].items()):
        store = edit.get("stores", {}).get(path)
        if not store:
            yield f"{label} — {path}", elapsed
            continue
        phases = {"discovery": store["discovery_ms"]}
        for check in store["checks"]:
            reason = check["reason"]
            if reason == "cold":
                module = check["module"]
                group = "entry" if module == path else "library" if module.startswith("<") else "project imports"
                reason = "cold " + group
            phases[reason] = phases.get(reason, 0) + check["ms"]
        phases["other"] = elapsed - sum(phases.values())
        for phase, ms in phases.items():
            yield f"{label} — {path} — {phase}", ms
    yield f"{label} — other", edit["total_ms"] - sum(edit["entry_ms"].values())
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
    profiles = [replay["projects"]["formatter"]["cold_profile"] for replay in (base, candidate)]
    if profiles[0].get("edit_kind", "comment") != profiles[1].get("edit_kind", "comment"):
        raise ValueError("cold formatter profiles need matching edit kinds")
    old, new = (dict(breakdown(report)) for report in profiles)
    for label in dict.fromkeys((*old, *new)):
        yield label, old.get(label, 0), new.get(label, 0)
