#!/usr/bin/env python3
"""Alternate verified native saves across revisions and an independent candidate control."""
import argparse
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import re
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
FORMAT = "crank.native-watch-pairs.v2"
LEGACY = "crank.native-watch-pairs.v1"
STAGES = ("_link_reusing", "link_driver", "publish_cache", "install")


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
    if result.get("inputs", inputs) != inputs:
        raise ValueError("generated watch inputs changed before seed")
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
    for name, tree in trees.items():
        reports[name]["revision"] = revision(tree)
        if reports[name]["revision"] != commits[name]:
            raise ValueError("a measured revision changed during replay")
    return {"format": FORMAT, "commits": commits, "harness_sha256": sha256(harness).hexdigest(),
            "machine": platform.machine(), "python": platform.python_version(),
            "clang": subprocess.check_output(["clang", "--version"], text=True).splitlines()[0],
            "orders": schedule, "workers": reports}


def validate(report):
    # Import after selecting the worker tree. An isolated worker must
    # never import the coordinator's compiler before loading its own.
    if __package__:
        from .benchmark_build_watch import validate_saves
    else:
        from benchmark_build_watch import validate_saves
    try:
        commits, workers = report["commits"], report["workers"]
        if (report["format"] not in (FORMAT, LEGACY) or set(commits) != set(NAMES) or set(workers) != set(NAMES)
                or not all(re.fullmatch("[0-9a-f]{40}", commits[name]) for name in NAMES)
                or commits["base"] == commits["candidate"] or commits["control"] != commits["candidate"]):
            raise ValueError("expected two revisions and an independent candidate control")
        if (not re.fullmatch("[0-9a-f]{64}", report["harness_sha256"])
                or not all(isinstance(report[k], str) and report[k].strip() for k in ("machine", "python", "clang"))):
            raise ValueError("missing watch harness or host identity")
        samples = len(report["orders"])
        if list(map(tuple, report["orders"])) != orders(samples):
            raise ValueError("expected balanced revision order")
        reference = None
        for name in NAMES:
            run = workers[name]
            identity = validate_saves(run)
            if (report["format"] == FORMAT or "revision" in run) and run.get("revision") != commits[name]:
                raise ValueError(f"{name} revision changed during replay")
            if (not run.get("inputs") or (report["format"] == FORMAT and "flags" not in run)
                    or len(run["samples"]) != samples or (reference is not None and identity != reference)):
                raise ValueError(f"{name} workload or verified save count differs")
            reference = identity
            profile = run["profiled_edit"]
            if type(profile["edit"]) is not int or profile["edit"] != samples + 1:
                raise ValueError(f"{name} attribution save differs")
            for arm in ARMS:
                for stage in STAGES:
                    elapsed = profile[arm]["stages"][stage]["inclusive_ns"]
                    if type(elapsed) is not int or elapsed < 0:
                        raise ValueError(f"{name} invalid {stage} timing")
        return workers
    except (KeyError, TypeError, AttributeError, OverflowError) as error:
        raise ValueError("malformed watch comparison") from error


def describe(report):
    workers = validate(report)
    commits = report["commits"]
    flags = " ".join(workers["base"].get("flags", ())) or "unrecorded in legacy artifact"
    lines = ["### Interleaved native saves", "",
             f"Base `{commits['base']}`, candidate and control `{commits['candidate']}`.",
             f"{report['machine']}, Python {report['python']}, {report['clang']}. Flags `{flags}`.", "",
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
            times = " | ".join(f"{stages[field]['inclusive_ns']/1e6:.2f}" for field in STAGES)
            lines.append(f"| {name} | {arm} | {times} |")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--read", type=Path, help="validate and summarize an existing watch-pairs.json offline")
    parser.add_argument("--worker", nargs=3, help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    if options.read:
        if options.worker or options.base or options.candidate or options.json:
            parser.error("--read cannot be combined with measurement paths")
        try:
            print(describe(json.loads(options.read.read_text(encoding="utf-8"))))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        return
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
