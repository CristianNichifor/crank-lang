"""Operations on imported sort_by callback templates in the KV body replay.

No compiler imports at module scope. The benchmark worker selects its tree.
Clone and instantiation are timed inside the caller's check. They can overlap
the generated body times and must not be added to them.
"""
from contextlib import contextmanager
import time


@contextmanager
def observe(rows, compiler_root):
    """Time the original operations, retaining their order and multiplicity."""
    if rows is None:
        yield
        return
    from unittest.mock import patch
    from crank_lang.frontend import closures

    path = str(compiler_root / "core" / "sort_by.crk")
    snapshot, clone, instantiate = closures._snapshot_template, closures.clone_ast, closures._instantiate

    def copy_operation(operation, original, fn):
        if fn.kind != "fn" or fn.token.file != path:
            return original(fn)
        start = time.process_time_ns()
        result = original(fn)
        elapsed = time.process_time_ns() - start
        rows.append(dict(operation=operation, function=fn.value, cpu_ns=elapsed))
        return result

    def substitute(checker, spec, mapping):
        if spec.token.file != path:
            return instantiate(checker, spec, mapping)
        start = time.process_time_ns()
        result = instantiate(checker, spec, mapping)
        elapsed = time.process_time_ns() - start
        rows.append(dict(operation="instantiate", function=spec.value, cpu_ns=elapsed,
                         reused_body_walk=result is not None))
        return result

    with (patch.object(closures, "_snapshot_template", lambda fn: copy_operation("snapshot", snapshot, fn)),
          patch.object(closures, "clone_ast", lambda fn: copy_operation("clone", clone, fn)),
          patch.object(closures, "_instantiate", substitute)):
        yield


def describe(report):
    rows = []
    for arm, runs in report["projects"].get("kv", {}).items():
        for turn, run in enumerate(runs, 1):
            for direction, events in run.get("sort_by_trace", {}).items():
                if not events: continue
                totals = []
                for operation in ("snapshot", "clone", "instantiate", "body"):
                    hits = [e for e in events if e["operation"] == operation]
                    totals.append(f"{len(hits)} / {sum(e['cpu_ns'] for e in hits) / 1e6:.3f}")
                bodies = [e for e in events if e["operation"] == "body"]
                top = max(bodies, key=lambda e: e["cpu_ns"], default=None)
                name = f"`{top['function']}` ({top['cpu_ns'] / 1e6:.3f})" if top else "—"
                change = {"new": "edit", "old": "undo"}[direction]
                rows.append(f"| {arm} | {turn} | {change} | {' | '.join(totals)} | {name} |")
    if not rows: return []
    return ["", "KV store sort_by callbacks in the body replay. Each cell gives count / CPU ms. "
            "Cloning and instantiation can occur inside a generated body check, so times overlap.", "",
            "| Tree | Round | Change | Snapshot | Clone | Instantiate | Generated checks | Slowest check (ms) |",
            "| --- | ---: | --- | ---: | ---: | ---: | ---: | --- |", *rows, ""]
