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
LINKED_LEGACY = "crank.linked-watch-pairs.v1"
LINKED = "crank.linked-watch-pairs.v2"
PROBE_FIELDS = ("startup_ns", "binding_import_ns", "call_ns", "exit_ns")
STAGES = ("_link_reusing", "link_driver", "publish_cache", "install")


def orders(samples):
    """Every revision occupies every position once per lowering order."""
    if samples < 6 or samples % 6:
        raise ValueError("use a positive multiple of six paired saves")
    a, b, c = NAMES
    return [(a, b, c), (b, a, c), (b, c, a), (a, c, b), (c, a, b), (c, b, a)] * (samples // 6)


def worker(tree, folder, samples, linked=False):
    # Each process imports exactly one compiler. A control never shares
    # a watch, a source folder or an output cache with the candidate.
    sys.path.insert(0, str(tree))
    from tools.bench import benchmark_build_watch as bench
    if not Path(bench.backend.__file__).resolve().is_relative_to(tree):
        raise ValueError("worker loaded the wrong compiler")
    inputs = {}

    def before_save(number):
        if number == 0 and not linked:
            inputs.update((file.name, sha256(file.read_bytes()).hexdigest())
                          for file in sorted((folder / "bench").glob("*.crk")))
        print(number, flush=True)
        if sys.stdin.readline() != "run\n":
            raise ValueError("save coordinator stopped")

    if linked:
        print(json.dumps(bench.linked_benchmark(folder, samples, before_save)), flush=True)
        return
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
def process(tree, folder, samples, linked=False):
    command = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker",
               str(tree), str(folder), str(samples)]
    if linked: command.append("--linked")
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
    """Run one worker at a time through the seed, measured saves and final result."""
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


def measure(base, candidate, samples, linked=False):
    schedule = orders(samples)
    trees = dict(base=base, candidate=candidate, control=candidate)
    commits = {name: revision(tree) for name, tree in trees.items()}
    harness = (Path(__file__).parent / Path(DRIVER).name).read_bytes()
    if any((tree / DRIVER).read_bytes() != harness for tree in trees.values()):
        raise ValueError("use the same benchmark_build_watch.py in both worktrees")
    with tempfile.TemporaryDirectory(prefix="watch-pairs-") as root, ExitStack() as stack:
        workers = {name: stack.enter_context(process(tree, Path(root) / name, samples, linked))
                   for name, tree in trees.items()}
        reports = interleave(workers, schedule)
    for name, tree in trees.items():
        reports[name]["revision"] = revision(tree)
        if reports[name]["revision"] != commits[name]:
            raise ValueError("a measured revision changed during replay")
    return {"format": LINKED if linked else FORMAT, "commits": commits, "harness_sha256": sha256(harness).hexdigest(),
            "machine": platform.machine(), "python": platform.python_version(),
            "clang": subprocess.check_output(["clang", "--version"], text=True).splitlines()[0],
            "orders": schedule, "workers": reports}


def driver():
    # An isolated worker must select its compiler tree before importing the harness.
    if __package__:
        from . import benchmark_build_watch
    else:
        import benchmark_build_watch
    return benchmark_build_watch


def linked_identity(run, samples, bench, *, probe):
    """Match Crank and provider bytes across workers. Runtime files belong to each revision."""
    if (set(run["cases"]) != set(bench.LINKED_CASES) or run["flags"] != [*bench.FLAGS, "--build-facts"]
            or type(run["parity_comparisons"]) is not int or run["parity_comparisons"] != samples + 1):
        raise ValueError("incomplete linked watch comparison")
    if probe:
        probes = run["shared_client_probe"]
        if set(probes) != set(ARMS):
            raise ValueError("incomplete shared client probes")
        for sample in probes.values():
            if (type(sample["answer"]) is not int or sample["answer"] != 41 + samples
                    or any(type(sample[key]) is not int or sample[key] < 0 for key in PROBE_FIELDS)):
                raise ValueError("invalid shared client probe")
    providers = []
    executable = None
    for case in bench.LINKED_CASES:
        rows = run["cases"][case]
        if not isinstance(rows, list) or len(rows) != samples:
            raise ValueError(f"{case} missing linked samples")
        bench.validate_timing_rows(rows, bench.LINKED_CLOCKS)
        shared = case.startswith("shared")
        public = set(bench.ARTIFACTS)
        public.update(("module.hpp", "module_ctypes.py") if shared else ("module.imports.h",))
        files = public | {"module.ir.json"}
        for index, row in enumerate(rows, 1):
            body = bench.linked_body(case, index)
            expected = 41 if case == "shared_comment" else 41 + index
            if (row["inputs"]["main.crk"] != sha256(body.encode()).hexdigest() or row["expected"] != expected
                    or any(not row["outputs"][arm] for arm in ARMS)):
                raise ValueError(f"{case} linked save identity differs")
            for arm in ARMS:
                outputs = row["outputs"][arm]
                # The producer's target determines the executable name.
                # All edits, lowerings and workers must agree on one name.
                image = "module.so"
                if not shared:
                    matches = outputs.keys() & {"program", "program.exe"}
                    if len(matches) != 1:
                        raise ValueError(f"{case} expected one executable")
                    image = matches.pop()
                    if executable is not None and image != executable:
                        raise ValueError(f"{case} executable changed during replay")
                    executable = image
                total, reused = row[arm]["objects"], row[arm]["objects_reused"]
                if (type(total) is not int or type(reused) is not int or total < 1 or not 0 <= reused <= total
                        or not files <= outputs.keys() or image not in outputs
                        or any(not re.fullmatch("[0-9a-f]{64}", outputs[key]) for key in (*files, image))):
                    raise ValueError(f"{case} invalid objects or output receipt")
            # IR includes lowering-specific metadata. Compare the public
            # artifacts that the live harness requires to match byte for byte.
            if any(row["outputs"]["fresh"][key] != row["outputs"]["incremental"][key]
                   for key in public):
                raise ValueError(f"{case} public artifacts differ")
            if case.startswith("foreign"):
                digest = row["foreign_object"]
                if not re.fullmatch("[0-9a-f]{64}", digest):
                    raise ValueError(f"{case} invalid provider")
                providers.append(digest)
        if case.startswith("foreign"):
            distinct = len({row["foreign_object"] for row in rows})
            if distinct != (samples if case == "foreign_object" else 1):
                raise ValueError(f"{case} unexpected provider changes")
    return executable, providers


def validate(report):
    bench = driver()
    try:
        commits, workers = report["commits"], report["workers"]
        if (report["format"] not in (FORMAT, LEGACY, LINKED, LINKED_LEGACY) or set(commits) != set(NAMES) or set(workers) != set(NAMES)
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
            if (report["format"] != LEGACY or "revision" in run) and run.get("revision") != commits[name]:
                raise ValueError(f"{name} revision changed during replay")
            if report["format"] in (LINKED, LINKED_LEGACY):
                identity = linked_identity(run, samples, bench, probe=report["format"] == LINKED)
                if reference is not None and reference != identity:
                    raise ValueError(f"{name} linked executable or provider differs")
                reference = identity
                continue
            identity = bench.validate_saves(run)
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
    linked = report["format"] in (LINKED, LINKED_LEGACY)
    flags = " ".join(workers["base"].get("flags", ())) or "unrecorded in legacy artifact"
    lines = ["### Interleaved native saves", "",
             f"Base `{commits['base']}`, candidate and control `{commits['candidate']}`.",
             f"{report['machine']}, Python {report['python']}, {report['clang']}. Flags `{flags}`.", "",
             "Medians in ms. Ratios pair the same edit. Control repeats the candidate independently.",
             "", "| Lowering | Milestone | Base | Candidate | Control | Candidate/base | Control/candidate range |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    if linked:
        lines[0] = "### Interleaved linked saves"
        bench = driver()
        for case in bench.LINKED_CASES:
            series = {name: workers[name]["cases"][case] for name in NAMES}
            append_timings(lines, series, bench.LINKED_CLOCKS, case + " / ")
        lines += ["", "Launch records client process creation. Running includes its verified execution through exit."]
        lines += ["", "Candidate intervals in ms, medians of differences within each save.",
                  "Reuse is the sum of reused objects over total generated objects across saves.", "",
                  "| Lowering | C to publication | Publication to launch | Launch to exit | Reuse |",
                  "| --- | ---: | ---: | ---: | ---: |"]
        for case in bench.LINKED_CASES:
            for arm in ARMS:
                rows = [row[arm] for row in workers["candidate"]["cases"][case]]
                intervals = [median(row[b] - row[a] for row in rows)
                             for a, b in zip(bench.LINKED_CLOCKS, bench.LINKED_CLOCKS[1:])]
                times = " | ".join(f"{value:.3f}" for value in intervals)
                reused = sum(row["objects_reused"] for row in rows)
                total = sum(row["objects"] for row in rows)
                lines.append(f"| {case} / {arm} | {times} | {reused}/{total} |")
        if report["format"] == LINKED:
            lines += ["", "Final shared_body image, one extra client per arm after all saves, excluded from medians.", "",
                      "| Revision | Lowering | Startup ms | Binding import ms | Call ms | Print and exit ms |",
                      "| --- | --- | ---: | ---: | ---: | ---: |"]
            for name in NAMES:
                for arm in ARMS:
                    probe = workers[name]["shared_client_probe"][arm]
                    times = " | ".join(f"{probe[key]/1e6:.6f}" for key in PROBE_FIELDS)
                    lines.append(f"| {name} | {arm} | {times} |")
        return "\n".join(lines)
    append_timings(lines, {name: workers[name]["samples"] for name in NAMES}, CLOCKS)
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


def append_timings(lines, series, clocks, prefix=""):
    for arm in ARMS:
        for field in clocks:
            rows = [[row[arm][field] for row in series[name]] for name in NAMES]
            base, candidate, control = rows
            paired = median(b / a for a, b in zip(base, candidate, strict=True))
            noise = [c / b for b, c in zip(candidate, control, strict=True)]
            times = " | ".join(f"{median(row):.2f}" for row in rows)
            lines.append(f"| {prefix}{arm} | {field} | {times} | {paired:.3f} | {min(noise):.3f}–{max(noise):.3f} |")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--linked", action="store_true", help="time shared library and foreign-object saves")
    parser.add_argument("--read", type=Path, help="validate and summarize a scalar or linked pairs report offline")
    parser.add_argument("--worker", nargs=3, help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    if options.read:
        if options.worker or options.base or options.candidate or options.json or options.linked:
            parser.error("--read cannot be combined with measurement paths")
        try:
            print(describe(json.loads(options.read.read_text(encoding="utf-8"))))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        return
    if options.worker:
        tree, folder, samples = options.worker
        return worker(Path(tree), Path(folder), int(samples), options.linked)
    if sys.platform != "linux" or not all((options.base, options.candidate, options.json)):
        parser.error("Linux and --base, --candidate, --json are required")
    report = measure(options.base.resolve(), options.candidate.resolve(), options.samples, options.linked)
    summary = describe(report)
    options.json.write_text(json.dumps(report, indent=2) + "\n")
    print(summary)


if __name__ == "__main__":
    main()
