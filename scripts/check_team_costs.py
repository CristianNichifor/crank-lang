"""Read the scoped-team measurements from a changed-path benchmark receipt.

The release checker handles the budget job and the separate platform tests
for real workers, fallback and unused-team costs. These ordinary main runs
measure the cost of the same scoped workload on the two Wasm engines.
"""
from pathlib import Path
import math
import re
import subprocess


def _tree(root, revision):
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", revision):
        raise ValueError("team cost receipt requires full commit IDs")
    result = subprocess.run(
        ["git", "--no-replace-objects", "rev-parse",
         f"{revision}^{{commit}}", f"{revision}^{{tree}}"],
        cwd=root, capture_output=True, text=True, timeout=10,
    )
    pair = result.stdout.split()
    if result.returncode or len(pair) != 2 or pair[0] != revision:
        raise ValueError(f"team cost commit unavailable: {revision}")
    return pair[1]


def team_costs(payload, expected_tree, *, root=None):
    """Return checked, JSON-safe evidence for one candidate Git tree."""
    if not isinstance(payload, dict) or payload.get("format") != "unified.bench-changed.v1":
        raise ValueError("missing changed-path team cost receipt")
    if root is None:
        root = Path(__file__).resolve().parents[1]
    revisions = {}
    for arm in ("base", "candidate"):
        commit = payload.get(arm)
        revisions[arm] = {"commit": commit, "tree": _tree(root, commit)}
    if revisions["candidate"]["tree"] != expected_tree:
        raise ValueError("team costs measured a different candidate tree")
    if revisions["base"]["tree"] == expected_tree:
        raise ValueError("team costs compare the candidate with itself")
    tools = payload.get("tools")
    required = ("python", "clang", "node", "wasm profiler", "benchmark probes")
    if not isinstance(tools, dict) or any(not isinstance(tools.get(k), str) or not tools[k].strip()
                                          for k in required):
        raise ValueError("missing team benchmark tool versions")
    evidence = payload.get("evidence")
    suites = payload.get("suites")
    if not isinstance(evidence, list) or not all(isinstance(row, dict) for row in evidence):
        raise ValueError("missing team cost evidence")
    costs = {}
    for engine in ("direct", "clang"):
        suite = engine + "-wasm"
        if not isinstance(suites, list) or suites.count(suite) != 1:
            raise ValueError(f"expected exactly one {suite} team benchmark")
        measurements = costs[suite] = {"base": {}, "candidate": {}}
        for metric in ("total", "op_weight", "copy_bytes", "fill_bytes", "cost", "result"):
            key = f"worker-team {engine} " + ("result" if metric == "result" else "executed " + metric)
            matches = [r for r in evidence if r.get("suite") == suite and r.get("key") == key]
            if len(matches) != 1:
                raise ValueError(f"expected one {key} row")
            row = matches[0]
            for arm, values in measurements.items():
                value = row.get(arm)
                if metric == "result":
                    valid = value == "0 "
                elif metric == "cost":
                    valid = type(value) in (float, int) and 0 < value < math.inf
                else:
                    valid = type(value) is int and value >= (1 if metric == "total" else 0)
                if not valid:
                    raise ValueError(f"invalid {arm} {key}")
                values[metric] = value
        for arm, values in measurements.items():
            weighted = 8 * (values["total"] + values["op_weight"]) + values["copy_bytes"] + values["fill_bytes"]
            if 8 * values["cost"] != weighted:
                raise ValueError(f"inconsistent {arm} {suite} team cost")
    return {"revisions": revisions, "tools": {k: tools[k] for k in required}, "workload": "worker-team",
            "measurements": costs}
