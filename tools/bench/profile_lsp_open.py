"""Instrumented stdio replay for editor_pairs, outside the latency samples.

Run the worker with the selected compiler checkout as cwd, including for a
base predating this script. Keep the existing per-module check/lower trace.
The additional counters separate handlers from the following idle pass. Their
inclusive times can overlap each other and the check/lower trace.
"""
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path
import sys
from time import perf_counter_ns
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

from crank_lang.frontend import frontend
from crank_lang.tooling import lsp_server
from tools.bench.profile_lsp_cold import BufferStore, _module_name, trace_opens


@contextmanager
def trace_inputs(workload):
    """Count physical input probes, parser runs and validated reuse per message."""
    from crank_lang.tooling import lsp_freshness

    rows = []
    active = None
    freshness_depth = 0
    handle, idle = lsp_server.Server.handle, lsp_server._idle

    def observe(row, call, *args):
        nonlocal active
        previous, active = active, row
        start = row["begin_ns"] = perf_counter_ns()
        try:
            return call(*args)
        finally:
            row["end_ns"] = perf_counter_ns()
            row["total_ms"] = (row["end_ns"] - start) / 1e6
            active = previous

    def request(server, message):
        row = {"method": message.get("method"), "timings": {}, "files": {}, "stores": []}
        rows.append(row)
        return observe(row, handle, server, message)

    def rest(server, inbox):
        # The close barrier ends at the reply. A collection immediately
        # after it can still delay receipt of the next didOpen.
        if not rows or inbox.current is None: return idle(server, inbox)
        row = rows[-1]["following_idle"] = {"timings": {}, "files": {}, "stores": []}
        return observe(row, idle, server, inbox)

    def timed(owner, name, *, source=None, probe=False, disk=False):
        original = getattr(owner, name)

        def measured(*args, **kwargs):
            nonlocal freshness_depth
            if active is None or (disk and not freshness_depth):
                return original(*args, **kwargs)
            if probe:
                freshness_depth += 1
            start = perf_counter_ns()
            try:
                return original(*args, **kwargs)
            finally:
                end = perf_counter_ns()
                elapsed = end - start
                if probe:
                    freshness_depth -= 1
                totals = active["timings"]
                if source is not None:
                    module = _module_name(Path(source(*args, **kwargs)), workload)
                    totals = active["files"].setdefault(module, {})
                field = totals.setdefault(name, {"calls": 0, "ms": 0.0})
                field["calls"] += 1
                field["ms"] += elapsed / 1e6
                if name in ("collect", "finish_analyses", "quiet"):
                    field.setdefault("intervals_ns", []).append((start, end))

        return patch.object(owner, name, measured)

    check = BufferStore.check_modules

    def completed(store):
        result = check(store)
        if active is not None:
            checked = set(store.rechecked)
            active["stores"].append({
                "entry": _module_name(Path(store.entry), workload),
                "kind": type(store).__name__,
                "rechecked": sorted(_module_name(Path(file), workload) for file in checked),
                "reused": sorted(_module_name(Path(file), workload) for file in store.done
                                 if str(file) not in checked)})
        return result

    def path(file, *args, **kwargs):
        return file

    with ExitStack() as stack:
        stack.enter_context(patch.object(lsp_server.Server, "handle", request))
        stack.enter_context(patch.object(lsp_server, "_idle", rest))
        stack.enter_context(timed(lsp_server.gc, "collect"))
        stack.enter_context(timed(lsp_server.Inbox, "quiet"))
        stack.enter_context(timed(lsp_server.Server, "finish_analyses"))
        stack.enter_context(patch.object(BufferStore, "check_modules", completed))
        stack.enter_context(timed(frontend.Parser, "program", source=lambda parser, **kw: parser.tokens[0].file or "<unknown>"))
        stack.enter_context(timed(lsp_server.Server, "_preview_open"))
        stack.enter_context(timed(lsp_server, "stale_entries", probe=True))
        stack.enter_context(timed(lsp_freshness, "_project", probe=True))
        stack.enter_context(timed(lsp_freshness, "_state", source=path, probe=True))
        if hasattr(lsp_freshness, "_finish_sources"):
            stack.enter_context(timed(lsp_freshness, "_finish_sources", probe=True))
        for name in ("read_bytes", "stat"):
            stack.enter_context(timed(Path, name, source=path, disk=True))
        yield rows


def main():
    workload, output = map(Path, sys.argv[1:])
    with trace_opens(workload) as opens, trace_inputs(workload) as inputs:
        status = lsp_server.serve()
    output.write_text(json.dumps({"opens": opens, "inputs": inputs}, allow_nan=False))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
