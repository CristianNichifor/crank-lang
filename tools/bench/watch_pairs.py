#!/usr/bin/env python3
"""Alternate verified native saves across revisions and an independent candidate control."""
import argparse
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import math
from pathlib import Path
import platform
from select import select
from statistics import median
import subprocess
import sys
import tempfile

NAMES = ("base", "candidate", "control")
ARMS = ("fresh", "incremental")
CLOCKS = ("save_to_c_ms", "save_to_published_ms", "save_to_running_ms")
DRIVER = "tools/bench/benchmark_build_watch.py"
FORMAT = "crank.native-watch-pairs.v1"


def orders(samples):
    """Every revision occupies every position once per lowering order."""
    if samples < 6 or samples % 6:
        raise ValueError("use a positive multiple of six paired saves")
    a, b, c = NAMES
    return [(a, b, c), (b, a, c), (b, c, a), (a, c, b), (c, a, b), (c, b, a)] * (samples // 6)


def worker(tree, folder, samples):
    # Each process imports exactly one compiler. A control never shares
    # a watch, a source folder or an output cache with the candidate.
    sys.path.insert(0, str(tree))
    from tools.bench import benchmark_build_watch as bench
    if not Path(bench.backend.__file__).resolve().is_relative_to(tree):
        raise ValueError("worker loaded the wrong compiler")
    inputs = {}

    def before_save(number):
        if number == 0:
            inputs.update((file.name, sha256(file.read_bytes()).hexdigest())
                          for file in sorted((folder / "bench").glob("*.crk")))
        print(number, flush=True)
        if sys.stdin.readline() != "run\n":
            raise ValueError("save coordinator stopped")

    result = bench.benchmark(folder, samples=samples, lines=150, modules=3, before_save=before_save)
    print(json.dumps({**result, "inputs": inputs}), flush=True)


def receive(proc):
    if not select([proc.stdout], [], [], 180)[0]:
        raise TimeoutError("native save worker timed out")
    message = proc.stdout.readline()
    if not message:
        raise ValueError("native save worker exited early")
    return json.loads(message)


@contextmanager
def process(tree, folder, samples):
    command = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker",
               str(tree), str(folder), str(samples)]
    with subprocess.Popen(command, cwd=tree, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            if receive(proc) != 0:
                raise ValueError("missing seed boundary")
            yield proc
            if proc.wait(timeout=15):
                raise ValueError("native save worker failed")
        finally:
            if proc.poll() is None: proc.kill()


def interleave(workers, schedule):
    """Only one process runs a pair at a time, including seed and attribution."""
    results = {}
    for number, order in enumerate([NAMES, *schedule, NAMES]):
        for name in order:
            proc = workers[name]
            proc.stdin.write("run\n")
            proc.stdin.flush()
            reply = receive(proc)
            if number == len(schedule) + 1:
                results[name] = reply
            elif reply != number + 1:
                raise ValueError(f"{name} lost synchronization at save {number}")
    return results


def revision(tree):
    run = ["git", "-C", str(tree)]
    status = subprocess.check_output([*run, "status", "--porcelain", "--", "crank", "crank.py", "crank_lang", "runtime"])
    if status:
        raise ValueError(f"compiler or runtime edits in {tree}")
    return subprocess.check_output([*run, "rev-parse", "HEAD"], text=True).strip()


def measure(base, candidate, samples):
    schedule = orders(samples)
    trees = dict(base=base, candidate=candidate, control=candidate)
    commits = {name: revision(tree) for name, tree in trees.items()}
    harness = (Path(__file__).parent / Path(DRIVER).name).read_bytes()
    if any((tree / DRIVER).read_bytes() != harness for tree in trees.values()):
        raise ValueError("use the same benchmark_build_watch.py in both worktrees")
    with tempfile.TemporaryDirectory(prefix="watch-pairs-") as root, ExitStack() as stack:
        workers = {name: stack.enter_context(process(tree, Path(root) / name, samples))
                   for name, tree in trees.items()}
        reports = interleave(workers, schedule)
    if any(revision(tree) != commits[name] for name, tree in trees.items()):
        raise ValueError("a measured revision changed during replay")
    return {"format": FORMAT, "commits": commits, "harness_sha256": sha256(harness).hexdigest(),
            "machine": platform.machine(), "python": platform.python_version(),
            "clang": subprocess.check_output(["clang", "--version"], text=True).splitlines()[0],
            "orders": schedule, "workers": reports}


def validate(report):
    commits, workers = report["commits"], report["workers"]
    if report["format"] != FORMAT or commits["base"] == commits["candidate"] or commits["control"] != commits["candidate"]:
        raise ValueError("expected two revisions and an independent candidate control")
    samples = len(report["orders"])
    if list(map(tuple, report["orders"])) != orders(samples):
        raise ValueError("expected balanced revision order")
    for name in NAMES:
        run = workers[name]
        if (run["format"] != "crank.build-watch.v1" or run["parity_comparisons"] != samples + 1
                or len(run["samples"]) != samples or run["profiled_edit"]["edit"] != samples + 1
                or not run["inputs"] or any(run[key] != workers["base"][key]
                                           for key in ("source_lines", "worker_modules", "inputs"))):
            raise ValueError(f"{name} workload or verified save count differs")
        for index, row in enumerate(run["samples"], 1):
            if row["edit"] != index or tuple(row["order"]) != (ARMS if index % 2 else ARMS[::-1]):
                raise ValueError(f"{name} edit or lowering order differs")
            for arm in ARMS:
                times = [row[arm][key] for key in CLOCKS]
                if ("stages" in row[arm] or not all(math.isfinite(x) and x > 0 for x in times)
                        or times != sorted(times)):
                    raise ValueError(f"{name} invalid or instrumented timing")
    return workers


def describe(report):
    workers = validate(report)
    lines = ["### Interleaved native saves", "",
             "Medians in ms. Ratios pair the same edit. Control repeats the candidate independently.",
             "", "| Lowering | Milestone | Base | Candidate | Control | Candidate/base | Control/candidate range |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for arm in ARMS:
        for field in CLOCKS:
            rows = [[row[arm][field] for row in workers[name]["samples"]] for name in NAMES]
            base, candidate, control = rows
            paired = median(b / a for a, b in zip(base, candidate, strict=True))
            noise = [c / b for b, c in zip(candidate, control, strict=True)]
            times = " | ".join(f"{median(row):.2f}" for row in rows)
            lines.append(f"| {arm} | {field} | {times} | {paired:.3f} | {min(noise):.3f}–{max(noise):.3f} |")
    lines += ["", "### Separate attribution save", "",
              "Each row is a single save. Link time includes the driver. These observations are excluded from the medians.",
              "", "| Revision | Lowering | Link ms | Driver ms | Cache publication ms | Installation ms |",
              "| --- | --- | ---: | ---: | ---: | ---: |"]
    for name in NAMES:
        for arm in ARMS:
            stages = workers[name]["profiled_edit"][arm]["stages"]
            fields = ("_link_reusing", "link_driver", "publish_cache", "install")
            times = " | ".join(f"{stages[field]['inclusive_ns']/1e6:.2f}" for field in fields)
            lines.append(f"| {name} | {arm} | {times} |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--worker", nargs=3, help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.worker:
        tree, folder, samples = options.worker
        return worker(Path(tree), Path(folder), int(samples))
    if sys.platform != "linux" or not all((options.base, options.candidate, options.json)):
        parser.error("Linux and --base, --candidate, --json are required")
    report = measure(options.base.resolve(), options.candidate.resolve(), options.samples)
    summary = describe(report)
    options.json.write_text(json.dumps(report, indent=2) + "\n")
    print(summary)


if __name__ == "__main__":
    main()
