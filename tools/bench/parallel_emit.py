"""Measure the opt-in parallel C emission against the ordinary emitter.

Every sample is a fresh interpreter that checks, lowers and writes module.c,
module.h and module.d as ``crank build --emit c`` does. The arms take turns in
rotating order and their files must be identical, or the run fails.

The arms are the ordinary emitter (``serial``) and ParallelCBackend with 1, 2,
3 or 4 emitting processes. The processes run on the CPUs of the caller's
affinity mask, which is never changed; an arm with more processes than CPUs is
refused, since its elapsed time would say nothing about parallelism.

Reported per arm, as medians over the samples:

- wall: from starting the interpreter to its exit, as a caller waits for it;
- CPU: user and system time of the process and its reaped workers;
- the steps of the emission, by the machine's monotonic clock;
- peak RSS of the parent and, with --memory, the PSS of all processes together
  when a worker finishes its bodies.

The saving is paired: each sample against the serial sample of its own round.
Bytecode is cached in a scratch folder, so PYTHONDONTWRITEBYTECODE does not add
a compilation of the compiler to every sample.

    python3 tools/bench/parallel_emit.py applications/kv/main.crk --samples 9
"""
import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
SERIAL = "serial"
ARMS = (SERIAL, "1", "2", "4")
CHOICES = (SERIAL, "1", "2", "3", "4")


def proportional_bytes(pid):
    """Memory of a process with each shared page divided among its owners."""
    with open(f"/proc/{pid}/smaps_rollup") as stream:
        for line in stream:
            if line.startswith("Pss:"): return int(line.split()[1]) * 1024
    raise ValueError("smaps_rollup has no Pss line")


def memory_probe():
    """Run in a worker when its bodies are done: the PSS of its parent and of every worker alive then."""
    parent = os.getppid()
    with open(f"/proc/{parent}/task/{parent}/children") as stream: workers = stream.read().split()
    total = proportional_bytes(parent)
    for pid in workers:
        try: total += proportional_bytes(pid)
        except (OSError, ValueError): pass  # it has just ended
    return total


def steps(report):
    """The emission's timeline in seconds, from a ParallelReport with at least one worker."""
    marks, workers = report.marks, report.workers
    answered = [worker for worker in workers if worker.times]
    found = {"before": marks["fork"] - marks["start"], "fork": marks["forked"] - marks["fork"],
             "parent_bodies": workers[0].asked - marks["forked"],
             # The parent waits from its first question to the last answer, but for the replay between them.
             "wait": sum(worker.received - worker.asked for worker in workers),
             "replay": workers[-1].received - workers[0].asked - sum(w.received - w.asked for w in workers),
             "after": marks["end"] - workers[-1].received, "generate": marks["end"] - marks["start"],
             "payload_bytes": sum(worker.payload_bytes for worker in workers),
             "worker_cpu": sum(w.usage.ru_utime + w.usage.ru_stime for w in workers if w.usage)}
    if answered:
        found["worker_bodies"] = max(w.times["emitted"] - w.times["started"] for w in answered)
        found["dump"] = max(w.times["dump"] for w in answered)
    return found


def sample(arm, source, output, min_nodes, share, memory):
    """One request in this fresh process; prints its measurements as JSON."""
    import resource
    gc.disable()  # as crank does
    sys.path.insert(0, str(ROOT))
    from crank_lang.backends.c import backend
    from crank_lang.frontend.modules import _compile_path_owned
    record, reports, spent = {"arm": arm}, [], []
    if arm == SERIAL:
        class Measured(backend.CBackend):
            def generate(self):
                before = time.perf_counter()
                try: return super().generate()
                finally: spent.append(time.perf_counter() - before)
    else:
        before = time.perf_counter()
        from crank_lang.backends.c.parallel_emit import ParallelCBackend
        record["import"] = time.perf_counter() - before

        class Measured(ParallelCBackend):
            worker_probe = staticmethod(memory_probe) if memory else None
            workers = int(arm)

            def generate(self):
                before = time.perf_counter()
                try: return super().generate()
                # Only the report: an emitter kept alive would be torn down at exit, in this arm alone.
                finally:
                    spent.append(time.perf_counter() - before)
                    reports.append(self.parallel_report)
        if min_nodes is not None: Measured.min_nodes = min_nodes
        if share is not None: Measured.parent_share = share
    backend.CBackend = Measured  # build() has no option for the experiment
    before = time.perf_counter()
    checker, diagnostics, inputs = _compile_path_owned(source)
    if diagnostics: raise ValueError(f"{source}: {diagnostics[0]}")
    checker.include_tests = False  # a build leaves the tests out
    checked = time.perf_counter()
    backend.build(checker, output, "native", emit="c", source_inputs=inputs, _owned_lowering=True)
    record["check"], record["build"], record["generate"] = checked - before, time.perf_counter() - checked, sum(spent)
    for report in reports:
        record["serial_reason"] = report.serial_reason
        if report.workers:
            record["steps"] = steps(report)
            record["replayed"], record["recovered"] = report.replayed, report.recovered
            record["workers"] = [{"functions": w.functions, "bodies": w.times["emitted"] - w.times["started"],
                                  "minor_faults": w.usage.ru_minflt} for w in report.workers if w.times and w.usage]
            if memory: record["pss"] = max(w.times["probe"] for w in report.workers if w.times)
    record["parent_peak_rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    print(json.dumps(record), flush=True)


def digests(folder):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(folder.iterdir()) if path.is_file()}


def launch(arm, source, output, scratch, options):
    """Run one sample; add its elapsed time and the CPU the kernel charged to all of its processes."""
    command = [sys.executable, str(Path(__file__).resolve()), "--sample", arm, "--output", str(output), str(source)]
    if options.min_nodes is not None: command += ["--min-nodes", str(options.min_nodes)]
    if options.share is not None: command += ["--share", str(options.share)]
    if options.memory: command.append("--memory")
    environment = {**os.environ, "PYTHONPYCACHEPREFIX": str(scratch / "bytecode")}
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    started = time.perf_counter()
    process = subprocess.Popen(command, stdout=subprocess.PIPE, cwd=ROOT, env=environment)
    text = process.stdout.read()
    _, status, usage = os.wait4(process.pid, 0)
    wall = time.perf_counter() - started
    process.stdout.close()
    process.returncode = os.waitstatus_to_exitcode(status)
    if process.returncode: raise ValueError(f"{arm} sample of {source} failed with {process.returncode}")
    return {**json.loads(text), "wall": wall, "cpu": usage.ru_utime + usage.ru_stime}


def compare(source, options):
    arms = options.arms
    samples, reference = {arm: [] for arm in arms}, None
    with tempfile.TemporaryDirectory(prefix="crank-parallel-emit-") as folder:
        scratch = Path(folder)
        for turn in range(-1, options.samples):  # the first round only warms the bytecode and file caches
            shift = turn % len(arms)
            for arm in arms[shift:] + arms[:shift]:
                output = scratch / "out"
                record = launch(arm, source, output, scratch, options)
                found = digests(output)
                for path in output.iterdir(): path.unlink()
                if not {"module.c", "module.h"} <= found.keys(): raise ValueError(f"{source}: no C was written")
                if reference is None: reference = found
                if found != reference: raise ValueError(f"{source}: {arm} wrote different files")
                if turn >= 0: samples[arm].append(record)
    return {"source": str(source), "digests": reference, "samples": samples, "summary": summarize(samples)}


def summarize(samples):
    """Medians per arm, and the paired saving against the serial sample of the same round."""
    summary = {}
    for arm, records in samples.items():
        entry = summary[arm] = {name: statistics.median(record[name] for record in records)
                                for name in ("wall", "cpu", "check", "build", "generate", "parent_peak_rss")}
        savings = [(base["wall"] - record["wall"]) / base["wall"] for base, record in zip(samples[SERIAL], records)]
        entry["saving"], entry["saving_range"] = statistics.median(savings), [min(savings), max(savings)]
        entry["serial_reason"] = records[0].get("serial_reason")
        if "import" in records[0]: entry["import"] = statistics.median(record["import"] for record in records)
        if "pss" in records[0]: entry["pss"] = max(record["pss"] for record in records)
        if all("steps" in record for record in records):
            entry["steps"] = {name: statistics.median(record["steps"][name] for record in records)
                              for name in records[0]["steps"]}
            entry["recovered"] = max(record["recovered"] for record in records)
    return summary


def render(result):
    lines = [result["source"], "  arm       wall ms   saving (paired, min..max)    CPU ms  generate  parent peak MiB"]
    for arm, s in result["summary"].items():
        low, high = s["saving_range"]
        lines.append(f"  {arm:7s} {s['wall'] * 1e3:9.1f}  {s['saving']:7.1%} ({low:6.1%}..{high:6.1%})  {s['cpu'] * 1e3:10.1f}"
                     f"  {s['generate'] * 1e3:8.1f}  {s['parent_peak_rss'] / 2**20:8.0f}"
                     + (f"  {s['pss'] / 2**20:.0f} MiB PSS of all" if "pss" in s else ""))
    for arm, s in result["summary"].items():
        if "steps" in s:
            t = {name: value * 1e3 for name, value in s["steps"].items()}
            lines.append(f"  {arm}: before {t['before']:.1f}, fork {t['fork']:.1f}, parent bodies {t['parent_bodies']:.1f}, "
                         f"wait {t['wait']:.1f}, replay {t['replay']:.1f}, after {t['after']:.1f} ms; slowest worker "
                         f"{t.get('worker_bodies', 0):.1f} + dump {t.get('dump', 0):.1f} ms; "
                         f"{s['steps']['payload_bytes'] / 1024:.0f} KiB; import {s['import'] * 1e3:.1f} ms")
        elif arm != SERIAL: lines.append(f"  {arm}: no worker ({s['serial_reason']})")
    return "\n".join(lines)


def limits():
    """The constraints this run really had: affinity and the cgroup's memory and CPU limits."""
    found = {"cpus": sorted(os.sched_getaffinity(0)), "load": os.getloadavg()}
    try:
        group = Path("/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().strip().split(":", 2)[2])
        for name in ("memory.max", "cpu.max"): found[name] = (group / name).read_text().strip()
    except (OSError, IndexError): pass
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sources", nargs="+", type=Path)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--arms", nargs="+", choices=CHOICES, default=list(ARMS), help="serial is always measured")
    parser.add_argument("--min-nodes", type=int, help="override the size below which no worker starts")
    parser.add_argument("--share", type=float, help="override the parent's share of the IR nodes")
    parser.add_argument("--memory", action="store_true", help="read PSS in the workers; its cost is part of their time")
    parser.add_argument("--json", type=Path, help="write every sample here")
    parser.add_argument("--sample", choices=CHOICES, help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path, help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.sample:
        return sample(options.sample, options.sources[0], options.output, options.min_nodes, options.share, options.memory)
    if options.samples < 1: parser.error("--samples must be positive")
    if sys.platform != "linux": parser.error("the measurement needs Linux")
    options.arms = [SERIAL, *(arm for arm in dict.fromkeys(options.arms) if arm != SERIAL)]
    constraints = limits()
    if max((int(arm) for arm in options.arms[1:]), default=1) > len(constraints["cpus"]):
        parser.error(f"more processes than the {len(constraints['cpus'])} usable CPUs")
    print("limits:", json.dumps(constraints), flush=True)
    results = []
    for source in options.sources:
        results.append(compare(source.resolve(), options))
        print(render(results[-1]), flush=True)
    if options.json:
        options.json.write_text(json.dumps({"limits": constraints, "python": sys.version, "results": results}, indent=2) + "\n")


if __name__ == "__main__":
    main()
