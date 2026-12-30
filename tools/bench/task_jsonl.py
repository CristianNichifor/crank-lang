"""Opt-in hosted trial of contiguous JSONL work, including preparation costs."""
import argparse
import json
from pathlib import Path
from statistics import median
import subprocess
import tempfile
import time

from tools.bench import task_scaling as tasks


SOURCE = tasks.ROOT / "benchmarks/task-jsonl/main.crk"
POLICIES = {"serial": "s", "adaptive": "a", "cap-128": "c", "bytes": "b"}
REPEATS = 40
ROWS = 16_384
STRIDE = 64


def records(spread, rows=ROWS):
    """Permute exactly the same records, moving large objects from the front to every 64th row."""
    if rows < STRIDE or rows % STRIDE:
        raise ValueError("the record count must be a positive multiple of 64")
    heavy = rows // STRIDE
    order = range(rows)
    if spread:
        order = (i // STRIDE if i % STRIDE == 0 else heavy + i - i // STRIDE - 1 for i in order)
    return [json.dumps({"message": "x" * (4096 if i < heavy else 16), "id": 10000 + i},
                       separators=(",", ":")).encode() + b"\n" for i in order]


def partition_sizes(lines, policy):
    """Predict bytes per nonempty claim, counting line terminators."""
    sizes = [len(line) for line in lines]
    if policy == "serial":
        return [sum(sizes)]
    if policy == "bytes":
        target = -(-sum(sizes) // 16)
        parts, used = [], 0
        for size in sizes:
            used += size
            if used >= target:
                parts.append(used)
                used = 0
        if used: parts.append(used)
        return parts
    if policy not in ("adaptive", "cap-128"):
        raise ValueError(policy)
    grain = -(-len(lines) // 16)
    if policy == "cap-128":
        grain = min(grain, 128)
    return [sum(sizes[i:i + grain]) for i in range(0, len(lines), grain)]


def sample(binary, policy, source, deadline, checksum, claims):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("JSONL trial exceeded eight minutes")
    source.seek(0)
    start = time.perf_counter_ns()
    output = subprocess.run([binary, POLICIES[policy]], stdin=source, cwd=tasks.ROOT, check=True,
                            timeout=min(remaining, 15), stdout=subprocess.PIPE).stdout
    wall = time.perf_counter_ns() - start
    actual, groups, prep, run = map(int, output.split())
    if (actual, groups) != (checksum, claims) or prep < 0 or run <= 0 or (policy == "serial" and prep):
        raise ValueError(f"{policy} returned invalid JSONL result {output[:128]!r}")
    return {"prepare_ns": prep, "run_ns": run, "total_ns": prep + run, "wall_ns": wall}


def trial(binary, lines, source, deadline):
    checksum = sum(json.loads(line)["id"] * (len(line) - 1) for line in lines)
    policies = list(POLICIES)
    results = {p: {"claim_bytes": partition_sizes(lines, p), "samples": []} for p in policies}
    for turn in range(REPEATS + 1):
        first = turn % len(policies)
        for policy in policies[first:] + policies[:first]:
            entry = results[policy]
            measured = sample(binary, policy, source, deadline, checksum, len(entry["claim_bytes"]))
            if turn:
                entry["samples"].append(measured)
    baseline = results["serial"]["samples"]
    for row in results.values():
        samples = row["samples"]
        row["median_ns"] = {key: median(s[key] for s in samples) for key in samples[0]}
        row["p95_total_ns"] = sorted(s["total_ns"] for s in samples)[(95 * REPEATS + 99) // 100 - 1]
        row["paired_speedup"] = {key: median(a[key] / b[key] for a, b in zip(baseline, samples, strict=True))
                                 for key in ("total_ns", "wall_ns")}
    return {"records": len(lines), "bytes": sum(map(len, lines)), "verified_sum": checksum, "policies": results}


def collect():
    deadline = time.monotonic() + 480
    report = {"runner": tasks.runner(), "participants": 4, "warmups": 1, "repeats": REPEATS, "layouts": {}}
    with tempfile.TemporaryDirectory(prefix="task-jsonl-") as directory:
        folder = Path(directory)
        effects = json.loads(tasks.invoke([*tasks.CRANK, "effects", SOURCE], deadline, 30))
        drains = [r for r in effects["tasks"] if r["function"] == "run"]
        if len(drains) != 4 or any(r["runs"] != "pool" for r in drains):
            raise ValueError("expected four pool-eligible JSONL drain sites")
        tasks.invoke([*tasks.CRANK, "build", SOURCE, "--target", "native", "--threads", "4", "--release",
                      "-o", folder / "native"], deadline, 90)
        for layout in ("prefix", "spread"):
            lines = records(layout == "spread")
            path = folder / "input.jsonl"
            path.write_bytes(b"".join(lines))
            with path.open("rb") as source:
                report["layouts"][layout] = trial(folder / "native/program", lines, source, deadline)
    return report


def summary(report):
    host = report["runner"]
    lines = ["## JSONL partition comparison", "",
             f"{host['architecture']} · {host['available_cpus']} available CPUs · four participants",
             "Total includes row indexing, partitioning and execution. Wall includes process startup and stdin. "
             "Speedups divide serial by policy time in each paired round before taking the median.", "",
             "| Layout | Policy | Claims | Largest bytes | Prep ms | Run ms | Total ms | P95 ms | Total speedup | Wall speedup |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for layout, data in report["layouts"].items():
        for policy, row in data["policies"].items():
            ms = row["median_ns"]
            parts, ratios = row["claim_bytes"], row["paired_speedup"]
            lines.append(f"| {layout} | {policy} | {len(parts)} | {max(parts):,} | "
                         f"{ms['prepare_ns']/1e6:.3f} | {ms['run_ns']/1e6:.3f} | {ms['total_ns']/1e6:.3f} | "
                         f"{row['p95_total_ns']/1e6:.3f} | {ratios['total_ns']:.2f}× | {ratios['wall_ns']:.2f}× |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    args = parser.parse_args(argv)
    if not tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    report = collect()
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
