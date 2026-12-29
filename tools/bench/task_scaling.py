"""Bounded GitHub-hosted Linux measurements of the native task executor."""
import argparse
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "benchmarks/tasks-parallel.crk"
# Each scope uses eight different seeds. Keep the independent reference cheap.
CASES = {"coarse": (16, 125_000), "tiny": (8192, 1)}
THREADS = (None, 1, 2, 4, 8)
REPEATS = 3
CRANK = [sys.executable, str(ROOT / "crank")]


def hosted():
    env = os.environ
    return (sys.platform == "linux" and env.get("GITHUB_ACTIONS") == "true"
            and env.get("RUNNER_OS") == "Linux"
            and env.get("RUNNER_ENVIRONMENT", env.get("CRANK_TASK_RUNNER")) == "github-hosted")


def cpu_model(cpuinfo):
    fields = {}
    for line in cpuinfo.splitlines():
        key, _, value = line.partition(":")
        fields.setdefault(key.strip(), value.strip())
    arm = " ".join(f"{key} {fields[key]}" for key in ("CPU implementer", "CPU part", "CPU revision")
                   if key in fields)
    return fields.get("model name") or arm or fields.get("Hardware") or platform.processor() or "unknown"


def runner():
    model = cpu_model(Path("/proc/cpuinfo").read_text())
    return {"cpu_model": model, "logical_cpus": os.cpu_count(), "available_cpus": len(os.sched_getaffinity(0)),
            "architecture": platform.machine(), "kernel": platform.release(),
            "revision": os.getenv("GITHUB_SHA"), "image": os.getenv("ImageVersion")}


def reference(scopes, rounds):
    total = 0
    for seed in range(1, scopes * 8 + 1):
        value = seed
        acc = 0
        for _ in range(rounds):
            value = value * 48271 % 2147483647
            acc += value ^ (value >> 7)
        total += acc % 1000000007
    return f"{total}\n".encode()


def program(scopes, rounds, parallel):
    # Reuse the entire benchmark up to its standalone entry point.
    body, marker, _ = SOURCE.read_text().partition("fn main(")
    if not marker:
        raise ValueError(f"{SOURCE} has no main")
    args, executor = ("host: Host", "task.parallel(host)") if parallel else ("", "task.sequential()")
    return body + (f"fn main({args}) -> Error!void {{\n"
                   f"    print(try workload({executor}, {scopes}, {rounds}))\n"
                   "}\n")


def invoke(command, deadline, limit):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("task scaling budget exhausted")
    return subprocess.run(command, cwd=ROOT, timeout=min(remaining, limit), check=True,
                          stdout=subprocess.PIPE).stdout


def build(folder, scopes, rounds, deadline):
    binaries = {}
    for parallel in (False, True):
        source = folder / ("parallel.crk" if parallel else "control.crk")
        source.write_text(program(scopes, rounds, parallel))
        if parallel:
            tasks = json.loads(invoke([*CRANK, "effects", source], deadline, 30))["tasks"]
            if len(tasks) != 8:
                raise ValueError(f"expected eight task sites, got {len(tasks)}")
        for threads in (THREADS[1:] if parallel else THREADS[:1]):
            destination = folder / f"native-{threads or 'control'}"
            flags = ["--threads", str(threads)] if parallel else []
            invoke([*CRANK, "build", source, "--target", "native", "--release", *flags, "-o", destination],
                   deadline, 90)
            binaries[threads] = destination / "program"
    return binaries, sum(task["runs"] == "pool" for task in tasks)


def measure(binaries, expected, scopes, deadline):
    samples = {n: [] for n in THREADS}
    # Rotate first position each pass to spread out timing drift.
    for turn in range(REPEATS + 1):
        for n in THREADS[turn:] + THREADS[:turn]:
            start = time.perf_counter_ns()
            output = invoke([binaries[n]], deadline, 15)
            elapsed = time.perf_counter_ns() - start
            if output != expected:
                raise ValueError(f"{binaries[n]} expected {expected!r}, got {output[:128]!r}")
            if turn:
                samples[n].append(elapsed)
    baseline = median(samples[1])
    rows = []
    for n, times in samples.items():
        duration = median(times)
        speedup = baseline / duration
        rows.append({"executor": "parallel" if n else "sequential", "threads": n,
                     "samples_ns": times, "median_ns": duration, "ns_per_scope": duration / scopes,
                     "speedup_vs_one": speedup, "efficiency": speedup / n if n else None})
    return rows


def collect():
    deadline = time.monotonic() + 480
    result = {"runner": runner(), "warmups": 1, "repeats": REPEATS, "cases": {}}
    for name, (scopes, rounds) in CASES.items():
        expected = reference(scopes, rounds)
        with tempfile.TemporaryDirectory(prefix=f"task-{name}-") as folder:
            binaries, pooled = build(Path(folder), scopes, rounds, deadline)
            rows = measure(binaries, expected, scopes, deadline)
        result["cases"][name] = {"scopes": scopes, "tasks_per_scope": 8, "rounds_per_task": rounds,
                                 "pool_eligible_sites": pooled, "verified_sum": int(expected), "rows": rows}
    return result


def summary(report):
    host = report["runner"]
    lines = ["## Native task scaling", "",
             f"{host['cpu_model']} · {host['available_cpus']} available of {host['logical_cpus']} logical CPUs",
             "", "End-to-end medians include startup and teardown. Speedup uses parallel with one thread.",
             "", "| Work | Pool eligible | Executor | Median ms | ns/scope | Speedup | Efficiency |",
             "| --- | ---: | --- | ---: | ---: | ---: | ---: |"]
    for name, case in report["cases"].items():
        for row in case["rows"]:
            label = f"parallel {row['threads']}" if row["threads"] else "sequential"
            efficiency = f"{row['efficiency']:.1%}" if row["threads"] else "—"
            eligible = f"{case['pool_eligible_sites']}/8" if row["threads"] else "—"
            lines.append(f"| {name} | {eligible} | {label} | {row['median_ns'] / 1e6:.3f} | "
                         f"{row['ns_per_scope']:.1f} | {row['speedup_vs_one']:.2f}× | {efficiency} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    args = parser.parse_args(argv)
    if not hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    report = collect()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
