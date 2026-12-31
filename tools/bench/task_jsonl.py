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
POLICIES = {"serial": "s", "indexed": "i", "adaptive": "a", "cap-64": "l",
            "cap-128": "c", "cap-256": "h", "bytes": "b"}
CAPS = {"cap-64": 64, "cap-128": 128, "cap-256": 256}
LAYOUTS = ("uniform", "prefix", "spread")
REPEATS = 42  # Each of seven policies follows each other policy seven times.
ROWS = 16_384
STRIDE = 64


def records(layout, rows=ROWS):
    """Match the byte budget of the uniform control to both permutations of the skewed input."""
    if layout not in LAYOUTS:
        raise ValueError(layout)
    if rows < STRIDE or rows % STRIDE:
        raise ValueError("the record count must be a positive multiple of 64")
    heavy = rows // STRIDE
    order = range(rows)
    if layout == "spread":
        order = (i // STRIDE if i % STRIDE == 0 else heavy + i - i // STRIDE - 1 for i in order)

    def length(i):
        if layout == "uniform":
            # 4096 + 63 * 16 == 16 * (79 + 80 + 80 + 80).
            return 79 if i % 4 == 0 else 80
        return 4096 if i < heavy else 16

    return [json.dumps({"message": "x" * length(i), "id": 10000 + i},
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
    if policy not in ("adaptive", "indexed") and policy not in CAPS:
        raise ValueError(policy)
    grain = -(-len(lines) // 16)
    if policy in CAPS:
        grain = min(grain, CAPS[policy])
    return [sum(sizes[i:i + grain]) for i in range(0, len(lines), grain)]


def reference(lines):
    scores = [json.loads(line)["id"] * (len(line) - 1) for line in lines]
    return sum(scores), sum(i * score for i, score in enumerate(scores, 1)), len(scores)


def sample(binary, policy, source, deadline, expected, *, cancel=False):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("JSONL trial exceeded eight minutes")
    source.seek(0)
    start = time.perf_counter_ns()
    selector = POLICIES[policy] + ("!" if cancel else "")
    output = subprocess.run([binary, selector], stdin=source, cwd=tasks.ROOT, check=True,
                            timeout=min(remaining, 15), stdout=subprocess.PIPE).stdout
    wall = time.perf_counter_ns() - start
    actual, ordered, rows, groups, prep, run = map(int, output.split())
    if ((actual, ordered, rows, groups) != expected or prep < 0 or run < 0
            or (not cancel and run == 0) or (policy == "serial" and prep)):
        raise ValueError(f"{policy} returned invalid JSONL result {output[:128]!r}")
    return {"prepare_ns": prep, "run_ns": run, "total_ns": prep + run, "wall_ns": wall}


def measured_orders():
    """Balance positions and ordered neighbors, including transitions between rounds."""
    policies = list(POLICIES)
    n = len(policies)
    # Seven is prime. Each nonzero stride visits every policy. Shifting the
    # start by twice that stride makes round boundaries advance by 3 * stride,
    # also a permutation of all nonzero strides.
    return [[policies[(2 * turn + slot) * stride % n] for slot in range(n)]
            for stride in range(1, n) for turn in range(n)]


def trial(binary, lines, source, deadline, *, smoke=False):
    expected = reference(lines)
    results = {p: {"claim_bytes": partition_sizes(lines, p), "participants": 1 if p in ("serial", "indexed") else 4,
                   "samples": []} for p in POLICIES}
    # Cancellation probes are correctness checks only. The first claim must
    # finish and no worker may acquire another after cancellation.
    for policy, entry in results.items():
        if policy == "serial":
            continue
        first = entry["claim_bytes"][0]
        used = 0
        prefix = []
        for line in lines:
            prefix.append(line)
            used += len(line)
            if used >= first:
                break
        if used != first or len(prefix) == len(lines):
            raise ValueError("a cancellation probe needs a nonempty unclaimed suffix")
        prefix_expected = reference(prefix)
        sample(binary, policy, source, deadline, (*prefix_expected, 1), cancel=True)
        entry["cancelled_after_rows"] = len(prefix)

    data = {"records": len(lines), "bytes": sum(map(len, lines)), "verified_sum": expected[0],
            "verified_ordered_sum": expected[1], "policies": results}
    # Close the cycle with a warmup in the final measured order. This puts
    # the correct predecessor immediately before the first measured sample.
    orders = measured_orders()
    for policy in orders[-1]:
        sample(binary, policy, source, deadline, (*expected, len(results[policy]["claim_bytes"])))
    if smoke:
        return data
    for order in orders:
        for policy in order:
            entry = results[policy]
            measured = sample(binary, policy, source, deadline, (*expected, len(entry["claim_bytes"])))
            entry["samples"].append(measured)
    for row in results.values():
        samples = row["samples"]
        row["median_ns"] = {key: median(s[key] for s in samples) for key in samples[0]}
        row["p95_total_ns"] = sorted(s["total_ns"] for s in samples)[(95 * REPEATS + 99) // 100 - 1]
        row["faster_than_adaptive"] = sum(s["total_ns"] < a["total_ns"]
                                          for s, a in zip(samples, results["adaptive"]["samples"], strict=True))
        for name, control in (("paired_speedup", "serial"), ("vs_indexed", "indexed"),
                              ("vs_adaptive", "adaptive"), ("vs_cap_128", "cap-128")):
            baseline = results[control]["samples"]
            row[name] = {key: median(a[key] / b[key] for a, b in zip(baseline, samples, strict=True))
                         for key in ("total_ns", "wall_ns")}
    return data


def collect(*, smoke=False):
    deadline = time.monotonic() + 480
    report = {"runner": tasks.runner(), "participants": 4, "warmups": 0 if smoke else 1,
              "repeats": 0 if smoke else REPEATS, "layouts": {}, "smoke": smoke}
    if not smoke:
        report["measured_orders"] = measured_orders()
    with tempfile.TemporaryDirectory(prefix="task-jsonl-") as directory:
        folder = Path(directory)
        effects = json.loads(tasks.invoke([*tasks.CRANK, "effects", SOURCE], deadline, 30))
        drains = [r for r in effects["tasks"] if r["function"] == "run"]
        if len(drains) != 4 or any(r["runs"] != "pool" for r in drains):
            raise ValueError("expected four pool-eligible JSONL drain sites")
        tasks.invoke([*tasks.CRANK, "build", SOURCE, "--target", "native", "--threads", "4", "--release",
                      "-o", folder / "native"], deadline, 90)
        for layout in LAYOUTS:
            lines = records(layout)
            path = folder / "input.jsonl"
            path.write_bytes(b"".join(lines))
            with path.open("rb") as source:
                report["layouts"][layout] = trial(folder / "native/program", lines, source, deadline, smoke=smoke)
    return report


def summary(report):
    host = report["runner"]
    if report.get("smoke"):
        return (f"## JSONL native correctness ({host['architecture']})\n\n"
                f"Verified all seven policies and six cancellation probes on each of three "
                f"{ROWS:,}-record layouts. No timing samples retained.\n")
    lines = ["## JSONL partition comparison", "",
             f"{host['architecture']} · {host['available_cpus']} available CPUs · up to four participants",
             "Total includes row indexing, partitioning and execution. Wall includes process startup and stdin. "
             "Speedups divide control by policy time in each paired round before taking the median. "
             "All indexed policies passed a separate cancellation probe after one claim.", "",
             "| Layout | Policy | Claims | Largest bytes | Prep ms | Run ms | Total ms | P95 ms | "
             "vs serial | Wall vs serial | vs indexed | vs cap 128 | vs adaptive | Wins vs adaptive |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for layout, data in report["layouts"].items():
        for policy, row in data["policies"].items():
            ms = row["median_ns"]
            parts, ratios = row["claim_bytes"], row["paired_speedup"]
            lines.append(f"| {layout} | {policy} | {len(parts)} | {max(parts):,} | "
                         f"{ms['prepare_ns']/1e6:.3f} | {ms['run_ns']/1e6:.3f} | {ms['total_ns']/1e6:.3f} | "
                         f"{row['p95_total_ns']/1e6:.3f} | {ratios['total_ns']:.2f}× | {ratios['wall_ns']:.2f}× | "
                         f"{row['vs_indexed']['total_ns']:.2f}× | {row['vs_cap_128']['total_ns']:.2f}× | "
                         f"{row['vs_adaptive']['total_ns']:.2f}× | {row['faster_than_adaptive']}/{len(row['samples'])} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="verify full-size inputs once without timing comparisons")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    args = parser.parse_args(argv)
    if not tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    report = collect(smoke=args.smoke)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
