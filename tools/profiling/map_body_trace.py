"""Observations of concrete map bodies during the KV edit and undo.

The two requests run in one worker. Raw trees include token positions and
local names, so their fingerprints are comparable only inside that worker.
The provider set covers the importing module, not just reads by one body.
Equality cannot establish that a body check may be skipped.
"""
from hashlib import sha256


def fingerprint(value):
    return sha256(repr(value).encode("utf-8", "backslashreplace")).hexdigest()


def dependencies(module):
    """Include inferred facts even when every declaration stays identical."""
    result = []
    for path in module.reach:
        provider = module.used[path]
        result.append({
            "module": path.name,
            "traits": provider.traits,
            "surface": provider.surface if path in module.direct else None,
            "items": {name: provider.digest_of(name) for name in sorted(module.items[path])},
        })
    return result


def snapshot(module, checks):
    """Attach the verified module's IR after the check and its later passes."""
    from crank_lang.incremental.program_join import _Canonical
    from crank_lang.semantics.module_interface import digest

    ir = module.kept.ir
    canonical = _Canonical(ir)
    for check in checks:
        fn = ir.functions.get(check["function"])
        check["lowered"] = digest(canonical.of(fn)) if fn is not None else None
    return {"checks": checks, "providers": dependencies(module),
            "records": digest(canonical.of(ir.records))}


def compare(edit, undo):
    """Report changed inputs and outcomes separately. Preserve request order and multiplicity."""
    changed = [key for key in ("providers", "records") if edit[key] != undo[key]]
    before, after = edit["checks"], undo["checks"]
    if [row["instance"] for row in before] != [row["instance"] for row in after]:
        changed.append("requests")
    else:
        for key in ("before", "after", "allocating", "lowered"):
            if any(a[key] != b[key] or a[key] is None for a, b in zip(before, after)):
                changed.append(key)
    return changed


def _cost(request):
    checks = request["checks"]
    return f"{len(checks)} / {sum(row['cpu_ns'] for row in checks) / 1e6:.3f}"


def _top(edit, undo):
    """Highest cost observed in both directions for the same specialization."""
    def totals(request):
        result = {}
        for row in request["checks"]:
            name = row["function"]
            result[name] = result.get(name, 0) + row["cpu_ns"]
        return result

    left, right = totals(edit), totals(undo)
    common = left.keys() & right.keys()
    if not common: return "—"
    name = max(common, key=lambda key: (min(left[key], right[key]), key))
    return f"`{name}` ({left[name] / 1e6:.3f} / {right[name] / 1e6:.3f})"


def describe(report):
    rows = []
    for arm, runs in report["projects"].get("kv", {}).items():
        for turn, run in enumerate(runs, 1):
            pair = run.get("map_body_trace")
            if not pair or not {"new", "old"} <= pair.keys(): continue
            edit, undo = pair["new"], pair["old"]
            if not edit["checks"] and not undo["checks"]:
                continue
            changed = ", ".join(compare(edit, undo)) or "none"
            rows.append(f"| {arm} | {turn} | {_cost(edit)} | {_cost(undo)} | {_top(edit, undo)} | {changed} |")
    if not rows: return []
    return ["", "KV store concrete map checks in the body replay. The JSON includes each instance and "
            "module-wide provider facts. Matching observations do not prove reuse is safe.", "",
            "| Tree | Round | Edit checks / CPU ms | Undo checks / CPU ms | Highest common minimum (edit / undo ms) | Changed or unavailable |",
            "| --- | ---: | ---: | ---: | --- | --- |", *rows, ""]
