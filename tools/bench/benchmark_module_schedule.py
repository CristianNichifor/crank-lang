#!/usr/bin/env python3
"""Check real programs module by module in worker processes, and compare with the serial checks.

    python3 tools/bench/benchmark_module_schedule.py applications/kv/main.crk --samples 5 --workers 1 2 4

Opt-in: crank check does not use these workers. Checking and lowering of each module are real; emitting C
is not part of it. The arms take turns in one process, in another order for each sample, after a round
that is not counted. Times are of the wall clock, from an empty store to the answer: reading, parsing, the
graph, starting the workers, checking, moving results and the rules of the whole program.

Every arm must give the modules, the warnings and, byte for byte, the stored interfaces of the serial
scheduled check, and that one must agree with ModuleStore. Otherwise this ends with status 1.

path is the longest chain of checks below one another, with the times of the run with one worker: no number
of workers gets below it. average is the busy time of all workers over the time from the first check to the
last. model is what makespan says for the same costs. Memory comes from a fresh process for each arm:
the sum of the proportional sizes (PSS) of all processes when the check is over, and the largest
resident size that one process had.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gc
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
from time import perf_counter
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import _TASK_FORMS_PARSED  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.incremental.module_cache import CachedStore, differences  # noqa: E402
from crank_lang.incremental.module_schedule import ParallelStore, ScheduledStore, makespan  # noqa: E402
from crank_lang.incremental.module_store import ModuleStore, WholeProgram  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.ir.parallel_verify import _usable_cpus  # noqa: E402


class NoWorkers(Exception):
    """A ParallelStore checked without workers."""


def limits():
    """What this process may use, as the kernel says."""
    found = {"cpus": sorted(os.sched_getaffinity(0)), "load": os.getloadavg(), "python": platform.python_version(), "memory_max": None, "cpu_max": None}
    try: group = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().split("::", 1)[1].strip().lstrip("/")
    except (OSError, IndexError): return found
    for folder in (group, *group.parents):
        if not folder.is_relative_to("/sys/fs/cgroup"): break
        try: memory, cpu = (folder / "memory.max").read_text().strip(), (folder / "cpu.max").read_text().split()
        except (OSError, ValueError): continue
        if memory != "max": found["memory_max"] = min(int(memory), found["memory_max"] or int(memory))
        if cpu[0] != "max": found["cpu_max"] = min(int(cpu[0]) / int(cpu[1]), found["cpu_max"] or float("inf"))
    return found


def usage():
    """KiB of this process now and at its largest, and the processors that it may use."""
    now = dict(line.split(":", 1) for line in Path("/proc/self/smaps_rollup").read_text().splitlines()[1:])
    most = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    return {"pss": int(now["Pss"].split()[0]), "peak_rss": int(most["VmHWM"].split()[0]), "cpus": sorted(os.sched_getaffinity(0))}


def processor():
    times = os.times()
    return times.user + times.system + times.children_user + times.children_system


def whole(entry):
    _, checker, diagnostics, _ = compile_path(entry)
    if diagnostics: raise WholeProgram(diagnostics[0].code)
    lower(checker)


def run(arm, entry):
    """(seconds, processor seconds, the store, the answer) of one check that starts with nothing."""
    gc.collect()
    store = None
    before, _TASK_FORMS_PARSED[0] = _TASK_FORMS_PARSED[0], False
    cpu, began = processor(), perf_counter()
    try:
        if arm == "whole": found = whole(entry)
        else:
            store = ModuleStore(entry) if arm == "store" else ScheduledStore(entry) if arm == "serial" else ParallelStore(entry, int(arm))
            store.on_exit = usage
            found = store.check_modules()
        ended, spent = perf_counter(), processor() - cpu
    finally:
        _TASK_FORMS_PARSED[0] = before
        # The digests that answer needs are in memory.
        if isinstance(store, ParallelStore): store.close()
    # Its times would pass for those of workers.
    if getattr(store, "serial_reason", None): raise NoWorkers(store.serial_reason)
    return ended - began, spent, store, found


def identities(store):
    """file -> digest of its stored form."""
    names = {}
    for path, module in store.modules.items():
        names[str(path)] = getattr(module, "identity", None) or CachedStore._write(SimpleNamespace(_put=lambda name, text: None), module)
    return names


def answer(store, found):
    return found.modules, [repr(warning) for warning in found.warnings], identities(store)


def concurrency(steps):
    """Seconds from the first check to the last, seconds with exactly n workers busy, and the longest chain."""
    events = sorted([(step.began, 1) for step in steps] + [(step.ended, -1) for step in steps])
    busy, last, levels = 0, events[0][0], {}
    for at, change in events:
        levels[busy] = levels.get(busy, 0.0) + at - last
        busy, last = busy + change, at
    return events[-1][0] - events[0][0], levels


def chain(plan, seconds):
    """(length, unit numbers) of the longest chain."""
    best = []
    for at, unit in enumerate(plan.units):
        length, below = max((best[held] for held in unit.depends), default=(0.0, ()), key=lambda held: held[0])
        best.append((length + seconds[at], (*below, at)))
    return max(best, key=lambda held: held[0])


def memory(entry, arm):
    """One check in a fresh process."""
    done = subprocess.run([sys.executable, __file__, str(entry), "--memory-of", arm], check=True, text=True, capture_output=True)
    return json.loads(done.stdout)


def memory_of(entry, arm):
    _, _, store, _ = run(arm, entry)
    parts = [usage(), *getattr(store, "ended", [])]
    print(json.dumps({"pss": sum(part["pss"] for part in parts), "peak_rss": max(part["peak_rss"] for part in parts),
                      "processes": len(parts), "cpus": sorted({tuple(part["cpus"]) for part in parts})}))


def measure(entry, samples, workers):
    arms = ["whole", "store", "serial", *map(str, workers)]
    times, cpus, runs, expected, wrong = {arm: [] for arm in arms}, {arm: [] for arm in arms}, {arm: [] for arm in arms}, None, []
    for sample in range(samples + 1):
        turn = sample % len(arms)
        order = arms if not sample else (arms[turn:] + arms[:turn])[::1 if sample % 2 else -1]
        for arm in order:
            seconds, cpu, store, found = run(arm, entry)
            if arm in {"whole", "store"}: pass
            elif expected is None:
                expected = answer(store, found)
                wrong += [f"serial check, {path}: {part} {group}" for path, part, group in differences(store)]
            elif answer(store, found) != expected: wrong.append(f"sample {sample}, arm {arm}: another answer")
            if getattr(store, "unscheduled", None): wrong.append(f"arm {arm}: dependencies outside the schedule")
            if sample:
                times[arm].append(seconds)
                cpus[arm].append(cpu)
                if arm.isdigit(): runs[arm].append((seconds, store.steps))
            if arm == "serial": plan, graph, last = store.schedule, store.graph, store
    # Nothing is timed any more, so these may run side by side.
    with ThreadPoolExecutor(2) as pool: sizes = dict(zip(arms, pool.map(lambda arm: memory(entry, arm), arms)))
    count = len(plan.units)
    report = {"entry": str(entry), "modules": count, "implicit_edges": len(graph.implicit), "frontiers": [len(held) for held in plan.frontiers],
              "lines": sum(len(source.splitlines()) for source in last.sources.values()), "wrong": wrong,
              "interface_digest": sha256(json.dumps(sorted(expected[2].items())).encode()).hexdigest(),
              "arms": {arm: {"wall_s": times[arm], "median_s": median(times[arm]), "cpu_s": median(cpus[arm]), **sizes[arm]} for arm in arms}}
    if workers[0] != 1: return report
    def cost(arm, part): return [median(next(part(step) for step in steps if step.unit == at) for _, steps in runs[arm]) for at in range(count)]
    checks, writes = cost("1", lambda step: step.checked - step.began), cost("1", lambda step: step.ended - step.checked)
    length, members = chain(plan, checks)
    report |= {"check_s": sum(checks), "write_s": sum(writes), "path_s": length, "stored_bytes": sum(step.size for step in runs["1"][0][1]),
               "path": [[graph.names[plan.units[at].modules[0]] or "(entry)", checks[at]] for at in members]}
    for arm in map(str, workers):
        spans = [concurrency(steps) for _, steps in runs[arm]]
        held = report["arms"][arm]
        held["span_s"] = median(span for span, _ in spans)
        held["outside_s"] = median(seconds - span for (seconds, _), (span, _) in zip(runs[arm], spans))
        held["average"] = median(sum(busy * seconds for busy, seconds in levels.items()) / span for span, levels in spans)
        held["most_busy"] = max(busy for _, levels in spans for busy, seconds in levels.items() if seconds)
        held["levels_s"] = {busy: median(levels.get(busy, 0.0) for _, levels in spans) for busy in range(int(arm) + 1)}
        held["workers_used"] = max(len({step.worker for step in steps}) for _, steps in runs[arm])
        # The same modules, checked while others run: more than one is contention, caches or pages copied after the fork.
        held["inflation"] = sum(cost(arm, lambda step: step.checked - step.began)) / sum(checks)
        held["model_span_s"] = makespan(plan, checks, int(arm), encode=writes)
        held["path_s"] = chain(plan, cost(arm, lambda step: step.checked - step.began))[0]
    return report


def show(report):
    arms, serial = report["arms"], report["arms"]["serial"]["median_s"]
    print(f"\n{report['entry']}: {report['modules']} modules, {report['lines']} lines, frontiers {report['frontiers']}")
    if "path" in report:
        chief = ", ".join(f"{name} {seconds * 1000:.0f}" for name, seconds in sorted(report["path"], key=lambda held: -held[1])[:3])
        print(f"  checks {report['check_s'] * 1000:.0f} ms, path {report['path_s'] * 1000:.0f} ms ({chief}), limit {report['check_s'] / report['path_s']:.2f}x")
    print(f"  {'arm':9}{'wall ms':>8}{'min':>7}{'max':>7}{'cpu ms':>8}{'/whole':>8}{'/serial':>8}{'span':>7}{'model':>7}{'average':>8}{'most':>5}{'PSS MiB':>9}{'RSS MiB':>9}")
    for arm, held in arms.items():
        line = f"  {arm + ' worker' * arm.isdigit() + 's' * (arm.isdigit() and arm != '1'):9}{held['median_s'] * 1000:8.0f}{min(held['wall_s']) * 1000:7.0f}{max(held['wall_s']) * 1000:7.0f}{held['cpu_s'] * 1000:8.0f}"
        line += f"{arms['whole']['median_s'] / held['median_s']:7.2f}x{serial / held['median_s']:7.2f}x"
        line += f"{held['span_s'] * 1000:7.0f}{held['model_span_s'] * 1000:7.0f}{held['average']:8.2f}{held['most_busy']:5}" if "span_s" in held else " " * 27
        print(line + f"{held['pss'] / 1024:9.0f}{held['peak_rss'] / 1024:9.0f}")
    print("  answers: " + ("equal in every run" if not report["wrong"] else "; ".join(report["wrong"])), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check programs module by module in worker processes, against the serial checks.")
    parser.add_argument("entries", nargs="+", type=Path)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--json", type=Path, help="Write every number here")
    parser.add_argument("--memory-of", help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    if options.memory_of: memory_of(options.entries[0], options.memory_of); return 0
    workers, held = sorted(set(options.workers)), limits()
    if options.samples < 1 or workers[0] < 1: parser.error("--samples and --workers must be positive")
    # The store would start fewer workers than the arm says.
    if workers[-1] > max(1, _usable_cpus()): parser.error(f"only {_usable_cpus()} processors may be used here: {held['cpus']}, quota {held['cpu_max'] or 'none'}")
    print(f"processors {held['cpus']}, quota {held['cpu_max'] or 'none'}, memory limit {held['memory_max'] or 'none'}, load {held['load'][0]:.1f}, Python {held['python']}, {options.samples} samples")
    reports, status = [], 0
    for entry in options.entries:
        try: report = measure(entry.resolve(), options.samples, workers)
        except WholeProgram as reason:
            reports.append({"entry": str(entry), "whole": str(reason)})
            print(f"\n{entry}: needs the whole program: {reason}", flush=True)
            continue
        except NoWorkers as reason:
            reports.append({"entry": str(entry), "no_workers": str(reason)})
            print(f"\n{entry}: no workers, nothing to compare: {reason}", flush=True)
            continue
        reports.append(report | {"entry": str(entry)})
        show(reports[-1])
        if report["wrong"]: status = 1
    if options.json: options.json.write_text(json.dumps({"limits": held, "samples": options.samples, "reports": reports}, indent=1) + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
