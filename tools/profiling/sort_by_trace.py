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
    from crank_lang.frontend.frontend import Checker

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

    # Count walks without starting a clock at every operand. Attribute each
    # to the source body checked at the time, including recursive callbacks.
    walks = {}

    def counted(method):
        def observe_walk(checker, *args, **kwargs):
            fn = checker.current
            if fn is not None and not checker._lowered and fn.token.file == path:
                counts = walks.setdefault(fn.value, {})
                counts[method.__name__] = counts.get(method.__name__, 0) + 1
            return method(checker, *args, **kwargs)
        return observe_walk

    first = len(rows)
    with (patch.object(Checker, "shared_roots", counted(Checker.shared_roots)),
          patch.object(Checker, "mentioned_roots", counted(Checker.mentioned_roots)),
          patch.object(Checker, "report_order", counted(Checker.report_order)),
          patch.object(closures, "_snapshot_template", lambda fn: copy_operation("snapshot", snapshot, fn)),
          patch.object(closures, "clone_ast", lambda fn: copy_operation("clone", clone, fn)),
          patch.object(closures, "_instantiate", substitute)):
        yield
    # Associate totals by function once even if a body ran repeatedly.
    for event in rows[first:]:
        if event["operation"] == "body":
            event["loan_walks"] = walks.pop(event["function"], {})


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
                counts = "n/a"
                if bodies and all("loan_walks" in e for e in bodies):
                    counts = " / ".join(str(sum(e["loan_walks"].get(key, 0) for e in bodies))
                                        for key in ("shared_roots", "mentioned_roots", "report_order"))
                rows.append(f"| {arm} | {turn} | {change} | {' | '.join(totals)} | {name} | {counts} |")
    if not rows: return []
    return ["", "KV store sort_by callbacks in the body replay. Each cell gives count / CPU ms. "
            "Cloning and instantiation can occur inside a generated body check, so times overlap.", "",
            "The final column counts shared-root, mentioned-root and diagnostic-order requests in generated source "
            "bodies. Wrappers add overhead. Compare uninstrumented timings separately.", "",
            "| Tree | Round | Change | Snapshot | Clone | Instantiate | Generated checks | Slowest check (ms) | Shared / mentioned / order |",
            "| --- | ---: | --- | ---: | ---: | ---: | ---: | --- | ---: |", *rows, ""]
