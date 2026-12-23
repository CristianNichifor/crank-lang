"""Audit of finished IR: serial against the forked experiment, start-up included.

Each project is checked and lowered once, outside the clock. The serial audit
and `verify` with each worker count then run on that same IR, in an order that
rotates by sample. An untimed serial audit precedes the timed one, which would
otherwise pay the page faults a preceding fork leaves behind. One worker is the serial audit through `verify`: it shows
the noise. A parallel time is the whole call: weighing, prerequisites, forks,
all shares, the reports and reaping the children. A sample counts only if the
requested number of processes really ran, and before timing each corrupted
program must fail with the same error in every audit.

Speedups are ratios of wall times within one sample. Under a cgroup quota the
kernel pauses the group once a period's budget is spent; samples in which it
did are counted and left out of the ratios.

Memory comes from a separate run outside the clock: each process reads its own
peak and private pages when it has finished its last replay.

Several projects run one after the other, each in its own interpreter: a fork
copies the page tables of everything the caller still holds. --samples 0 only
compares the rejections, and --no-rejections only measures, so that the first
can run beside other work.

  python3 tools/bench/parallel_verify.py --lines 2000 5000 --output outputs/parallel-verify

Ratios above 1 favour the experiment. Projects are the generated ones of
benchmark_scalability.py; --file adds existing programs.
"""
import argparse
import gc
import json
import os
from pathlib import Path
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from crank_lang.interpreter.runtime import DEEP_PYTHON_FRAMES
from crank_lang.ir import parallel_verify, pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.bench.benchmark_scalability import generate_workload
from tools.checks.conformance import checked

QUOTA = parallel_verify.cpu_quota()
PAUSE = 0.11 if QUOTA else 0  # longer than the usual cgroup period of 100 ms

STAGES = {"structural": ("lowered IR structure",),
          "backend-input": ("C backend reused IR", "C backend input")}


def rejection(audit, ir, stages):
    try:
        audit(ir, *stages)
    except IRInvariantError as error:
        return error.diagnostic.message, id(error.node)
    return None


def check_rejections(ir, workers):
    """A corrupted first, middle and last function, and all three at once, fail alike."""
    def reference(fn):
        return next((n for n in pass_verify.nodes(fn.children) if n.kind == "name" and "binding" in n.attrs), None)

    named = [name for name, fn in ir.functions.items() if reference(fn)]
    picks = {named[0], named[len(named) // 2], named[-1]}
    before = ir.dump()
    for broken in (*({name} for name in sorted(picks)), picks):
        changed = [(node, node.attrs["binding"]) for node in (reference(ir.functions[name]) for name in broken)]
        for node, _ in changed:
            node.attrs["binding"] = "@undeclared"
        for stages in STAGES.values():
            expected = rejection(parallel_verify.serial, ir, stages)
            for count in workers:
                found = rejection(lambda *a: parallel_verify.verify(*a, workers=count, force=True), ir, stages)
                if expected is None or found != expected:
                    raise SystemExit(f"different rejection for {sorted(broken)}: {expected} and {found}")
        for node, binding in changed:
            node.attrs["binding"] = binding
    if ir.dump() != before:
        raise SystemExit("the program was not restored")
    return len(picks) + 1


def throttled():
    """How often the kernel has paused this cgroup, or None if it does not say."""
    try:
        path = next(line[3:].strip() for line in open("/proc/self/cgroup") if line.startswith("0::"))
        return next(int(line.split()[1]) for line in open(f"/sys/fs/cgroup{path}/cpu.stat")
                    if line.startswith("nr_throttled"))
    except (OSError, StopIteration):
        return None


def timed(action):
    time.sleep(PAUSE)
    paused = throttled()
    before = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    started = time.perf_counter()
    result = action()
    wall = time.perf_counter() - started
    after = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    cpu = sum(b.ru_utime + b.ru_stime - a.ru_utime - a.ru_stime for a, b in zip(before, after))
    time.sleep(PAUSE)  # a pause of the group is counted when its period ends
    return result, {"wall": wall, "cpu": cpu, "faults": sum(b.ru_minflt - a.ru_minflt for a, b in zip(before, after)),
                    "throttled": paused is not None and throttled() != paused}


def memory(ir, stages, count):
    """KiB by process, the caller first: peak resident, and private pages at the end."""
    run, (source, sink) = parallel_verify._Worker.run, os.pipe()

    def reporting(worker, at):
        run(worker, at)
        if at:
            row = [resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                   parallel_verify._kib("/proc/self/smaps_rollup", "Private_Dirty:")]
            os.write(sink, json.dumps([os.getpid() != caller, *row]).encode() + b"\n")

    caller = os.getpid()
    parallel_verify._Worker.run = reporting
    try:
        outcome = parallel_verify.verify(ir, *stages, workers=count, force=True)
    finally:
        parallel_verify._Worker.run = run
        os.close(sink)
        with open(source, encoding="ascii") as lines:
            rows = sorted(map(json.loads, lines))
    if outcome.mode != "parallel" or len(rows) != count:
        raise SystemExit("no complete memory report")
    return {"peak_kib": [row[1] for row in rows], "private_kib": [row[2] for row in rows]}


def measure(ir, stages, samples, workers):
    modes, rows, outcomes = ("serial", *workers), [], {}
    for sample in range(samples + 1):
        row = {}
        for mode in modes[sample % len(modes):] + modes[:sample % len(modes)]:
            if mode == "serial":
                # After a fork the caller's next pass pays page faults that belong to the experiment.
                parallel_verify.serial(ir, *stages)
                _, row[mode] = timed(lambda: parallel_verify.serial(ir, *stages))
                continue
            outcome, row[mode] = timed(lambda: parallel_verify.verify(ir, *stages, workers=mode, force=True))
            if len(outcome.cpu) != (mode if mode > 1 else 0):
                raise SystemExit(f"not {mode} processes: {outcome}")
            row[mode]["replay_cpu"], outcomes[mode] = outcome.cpu, outcome
        if sample:  # the first round warms every path
            rows.append(row)
    found = {}
    for mode in modes:
        clean = [row for row in rows if not row["serial"]["throttled"] and not row[mode]["throttled"]]
        found[mode] = {
            **{key: statistics.median(row[mode][key] for row in rows) for key in ("wall", "cpu", "faults")},
            "unthrottled": len(clean), "speedups": sorted(row["serial"]["wall"] / row[mode]["wall"] for row in clean)}
        if mode in outcomes and mode > 1:
            found[mode] |= {
                "replay_cpu": [[statistics.median(row[mode]["replay_cpu"][process][at] for row in rows) for at in (0, 1)]
                               for process in range(mode)],
                "functions": [[len(share) for share in split] for split in outcomes[mode].shares],
                "memory": memory(ir, stages, mode)}
    return found, rows


def project(name, source, samples, workers, rejections):
    started = time.perf_counter()
    ir = checked(source)
    lowering = time.perf_counter() - started
    row = {"name": name, "functions": len(ir.functions), "lowering_seconds": lowering,
           "statements": sum(map(parallel_verify._statements, ir.functions.values())),
           "rss_mib": parallel_verify._kib("/proc/self/status", "VmRSS:") // 1024,
           "matching_rejections": check_rejections(ir, workers) if rejections else None}
    print(f"{name}: {row['functions']} functions, {row['statements']} statements, {row['rss_mib']} MiB, "
          f"checked and lowered in {lowering * 1e3:.0f} ms, "
          f"rejections compared: {row['matching_rejections'] or 'none'}", flush=True)
    if not samples:
        return row
    for label, stages in STAGES.items():
        found, rows = measure(ir, stages, samples, workers)
        row[label] = {"modes": found, "samples": rows}
        for mode, result in found.items():
            line = f"  {label} {mode}: {result['wall'] * 1e3:.1f} ms, cpu {result['cpu'] * 1e3:.1f} ms"
            if mode != "serial":
                ratios = result["speedups"]
                line += (f", x{statistics.median(ratios):.2f} ({ratios[0]:.2f}-{ratios[-1]:.2f}, {len(ratios)}/{samples})"
                         if ratios else ", every sample throttled")
            if "memory" in result:
                line += (", replays " + " ".join("/".join(f"{part * 1e3:.0f}" for part in cpu) for cpu in result["replay_cpu"])
                         + f" ms, private in children {sum(result['memory']['private_kib'][1:]) // 1024} MiB")
            print(line, flush=True)
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lines", type=int, nargs="*", default=[5000])
    parser.add_argument("--file", type=Path, nargs="*", default=[])
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--no-rejections", action="store_true")
    parser.add_argument("--output", type=Path, default=ROOT / "outputs" / "parallel-verify")
    args = parser.parse_args(argv)
    if args.samples < 0 or any(lines < 1 for lines in args.lines):
        parser.error("lines must be positive and samples not negative")
    if any(not 1 <= count <= parallel_verify.MAXIMUM_WORKERS for count in args.workers):
        parser.error(f"workers must be 1 to {parallel_verify.MAXIMUM_WORKERS}")
    args.output.mkdir(parents=True, exist_ok=True)
    projects = [("--lines", str(lines), f"generated-{lines}") for lines in args.lines]
    projects += [("--file", str(path.resolve()), f"{path.resolve().parent.name}-{path.stem}") for path in args.file]
    if len(projects) > 1:
        options = ["--samples", str(args.samples), "--workers", *map(str, args.workers),
                   *["--no-rejections"] * args.no_rejections]
        for option, value, name in projects:
            subprocess.run([sys.executable, __file__, *(["--lines"] if option == "--file" else []), option, value,
                            *options, "--output", str(args.output / name)], check=True)
        return 0
    sys.setrecursionlimit(max(sys.getrecursionlimit(), DEEP_PYTHON_FRAMES))
    gc.disable()  # as ./crank build does
    report = {"python": sys.version, "platform": platform.platform(), "cpus": len(os.sched_getaffinity(0)), "cpu_quota": QUOTA,
              "memory_room_kib": parallel_verify.memory_room(), "workers": args.workers,
              "load_average_at_start": os.getloadavg(), "samples": args.samples}
    with pass_verify.verification("native"), tempfile.TemporaryDirectory() as folder:
        for option, value, name in projects:
            source = generate_workload(Path(folder) / value, lines=int(value)).source if option == "--lines" else Path(value)
            report["project"] = project(name, source, args.samples, args.workers, not args.no_rejections)
    report["load_average_at_end"] = os.getloadavg()
    (args.output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
