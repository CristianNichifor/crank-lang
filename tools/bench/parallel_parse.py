"""Parallel module parsing (crank_lang/incremental/parallel_parse.py) against the serial parse of one program.

    python3 tools/bench/parallel_parse.py applications/kv/main.crk --workers 1 2 --artifacts
    python3 tools/bench/parallel_parse.py cli --workers 2 -- build main.crk --emit c -o out

The first form checks that both give the same program, then measures costs (CPU time of each step) and wall
(elapsed time of whole loads). Each wall sample is a new process and the serial and parallel samples of a
project alternate, so a busy machine slows all of them alike. Loading is everything up to the resolved
program, before the checker. Give it a CPU for each worker and one more. The second form runs the ordinary
command line with parallel parsing installed; nothing in Crank does that by itself.
"""
import argparse
from contextlib import contextmanager
import gc
import hashlib
import json
import os
from pathlib import Path
try: import resource
except ImportError: resource = None  # Windows, where nothing here can be measured
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from crank_lang.frontend.modules import ModuleLoader, _parse_module  # noqa: E402
from crank_lang.incremental import parallel_parse  # noqa: E402
from crank_lang.incremental.parallel_parse import MAX_WORKERS, ParallelParse, decode, encode, scout  # noqa: E402

ATOMS = (str, int, bool, float, bytes, type(None))


def difference(left, right):
    """The first difference of two object graphs, or None: types, values, key order and which parts are shared."""
    there, back, stack = {}, {}, [(left, right, "root")]
    while stack:
        a, b, place = stack.pop()
        if type(a) is not type(b): return place, type(a).__name__, type(b).__name__
        if type(a) in ATOMS:
            if a != b: return place, a, b
            continue
        if id(a) in there or id(b) in back:
            if there.get(id(a)) != id(b) or back.get(id(b)) != id(a): return place, "sharing", type(a).__name__
            continue
        there[id(a)], back[id(b)] = id(b), id(a)
        if type(a) in (list, tuple):
            if len(a) != len(b): return place, len(a), len(b)
            stack.extend((x, y, f"{place}[{at}]") for at, (x, y) in enumerate(zip(a, b)))
        elif type(a) in (set, frozenset):
            if a != b: return place, a, b
        else:
            if type(a) is not dict:
                a, b = ({name: getattr(x, name) for name in getattr(type(x), "__slots__", None) or vars(x)} for x in (a, b))
            if list(a) != list(b): return place, list(a), list(b)
            stack.extend((value, b[key], f"{place}.{key}") for key, value in a.items())
    return None


@contextmanager
def forced(workers):
    """Start this many workers whatever the CPUs, so that a quota of one CPU can still test the transport."""
    held = parallel_parse.usable_workers
    parallel_parse.usable_workers = lambda wanted: min(wanted, workers, MAX_WORKERS)
    try: yield
    finally: parallel_parse.usable_workers = held


@contextmanager
def installed(workers, min_bytes):
    """Every loader without a parse cache parses with workers while it discovers its modules."""
    held = ModuleLoader.discover
    def discover(self, path, implicit_modules=()):
        if self.parse_cache is not None or self.inline_sources: return held(self, path, implicit_modules)
        with ParallelParse(path, workers=workers, target=self.target, platform=self.platform, min_bytes=min_bytes) as parses:
            self.parse_cache = parses
            try: return held(self, path, implicit_modules)
            finally: self.parse_cache = None
    ModuleLoader.discover = discover
    try: yield
    finally: ModuleLoader.discover = held


def load(entry, workers=None):
    """(program, elapsed seconds, the parser) of one load; workers None is the untouched serial path."""
    started = time.perf_counter()
    if workers is None: return ModuleLoader().discover(entry), time.perf_counter() - started, None
    with ParallelParse(entry, workers=workers, min_bytes=0) as parses:
        program = ModuleLoader(parse_cache=parses).discover(entry)
        started_workers = parses.workers
    elapsed = time.perf_counter() - started
    return program, elapsed, {"workers": started_workers, "remote": parses.remote, "ahead": parses.ahead,
                              "serial": parses.serial, "payload_bytes": parses.received_bytes}


def cpu(run, *args):
    started = time.process_time_ns()
    result = run(*args)
    return result, (time.process_time_ns() - started) / 1e6


def costs(entry, runs):
    """CPU milliseconds of each step, the median of runs, and one row per module in the order of the loader."""
    samples = []
    for _ in range(runs):
        loader = ModuleLoader()
        gc.collect()
        _, whole = cpu(loader.discover, entry)
        guessed, scouting = cpu(scout, entry)
        rows = []
        for path, source in loader.sources.items():
            tree, parsing = cpu(_parse_module, Path(path), source)
            data, encoding = cpu(encode, tree)
            _, decoding = cpu(decode, data)
            rows.append((parsing, encoding, decoding, len(data)))
        def forks():
            with forced(2): parses = ParallelParse(entry, workers=2, min_bytes=0)
            parses.close()
        _, starting = cpu(forks)
        samples.append((whole, scouting, max(0.0, starting - scouting) / 2, rows))
    middle = statistics.median
    known = {str(path) for path, _ in guessed}
    rows = [{"file": path, "lines": source.count("\n"), "bytes": len(source), "guessed": path in known,
             **{name: middle(sample[3][at][column] for sample in samples)
                for column, name in enumerate(("parse", "encode", "decode", "payload"))}}
            for at, (path, source) in enumerate(loader.sources.items())]
    parse = sum(row["parse"] for row in rows)
    whole = middle(sample[0] for sample in samples)
    return {"load": whole, "parse": parse, "resolve": max(0.0, whole - parse), "encode": sum(row["encode"] for row in rows),
            "decode": sum(row["decode"] for row in rows), "scout": middle(sample[1] for sample in samples),
            "start_per_worker": middle(sample[2] for sample in samples), "payload_bytes": sum(row["payload"] for row in rows),
            "largest_parse": max(row["parse"] for row in rows)}, rows


def sample(workers, entry):
    """One load in this new process, as a command does it: garbage collection off, the compiler imported."""
    import crank  # noqa: F401
    gc.disable()
    before = sum(os.times()[:4])
    with forced(int(workers)): _, elapsed, used = load(Path(entry), int(workers) or None)
    # ru_maxrss would be that of the process that started this one, if larger: it survives exec.
    peak = next(int(line.split()[1]) for line in Path("/proc/self/status").read_text().splitlines() if line.startswith("VmHWM"))
    print(json.dumps({"ms": elapsed * 1e3, "cpu_ms": (sum(os.times()[:4]) - before) * 1e3, **(used or {}),
                      "rss_kb": peak,
                      "worker_rss_kb": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss}))


def wall(entry, arms, runs):
    """Elapsed milliseconds for each number of workers, 0 being the serial path. The first arm changes each round."""
    found = {arm: [] for arm in arms}
    for at in range(runs):
        for arm in (*arms[at % len(arms):], *arms[:at % len(arms)]):
            run = subprocess.run([sys.executable, __file__, "sample", str(arm), str(entry)], capture_output=True, text=True, check=True)
            found[arm].append(json.loads(run.stdout))
    result = {}
    for arm, rows in found.items():
        result[arm] = {name: statistics.median(row[name] for row in rows) for name in rows[0]}
        result[arm].update(min=min(row["ms"] for row in rows), max=max(row["ms"] for row in rows))
    for row in result.values(): row["speedup"] = result[0]["ms"] / row["ms"]
    return result


def memory(entry, workers):
    """Memory only each worker has, read when it has parsed its last module, and the trees they share; kilobytes."""
    held = ParallelParse._work
    with tempfile.TemporaryDirectory() as folder:
        def work(self, *rest):
            held(self, *rest)
            fields = dict(line.split(":", 1) for line in Path("/proc/self/smaps_rollup").read_text().splitlines()[1:])
            Path(folder, str(os.getpid())).write_text(str(int(fields["Private_Dirty"].split()[0])))
        ParallelParse._work = work
        try:
            with ParallelParse(entry, workers=workers, min_bytes=0) as parses:
                ModuleLoader(parse_cache=parses).discover(entry)
                while parses._streams: parses._receive(True)
                shared = parses.received_bytes // 1024
        finally: ParallelParse._work = held
        private = sorted(int(path.read_text()) for path in Path(folder).iterdir())
    return {"worker_private_kb": private, "shared_tree_kb": shared, "parent_peak_rss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}


def artifacts(entry, workers):
    """Digests of what the command line writes for C and for Direct Wasm, serial and parallel, to the same folder."""
    result = {}
    for name, options in (("c", ["--emit", "c"]), ("direct-wasm", ["--target", "wasm", "--wasm-backend", "direct"])):
        found = []
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder, "out")
            for command in ([str(ROOT / "crank")], [__file__, "cli", "--force", "--workers", str(workers), "--"]):
                started = time.perf_counter()
                run = subprocess.run([sys.executable, *command, "build", str(entry), *options, "-o", str(out)],
                                     capture_output=True, text=True)
                elapsed = time.perf_counter() - started
                files = {str(path.relative_to(out)): hashlib.sha256(path.read_bytes()).hexdigest()
                         for path in sorted(out.rglob("*")) if path.is_file()} if out.exists() else {}
                found.append((run.returncode, run.stdout, run.stderr, files))
                if len(found) == 1: serial = elapsed
                shutil.rmtree(out, ignore_errors=True)
        result[name] = {"same": found[0] == found[1], "status": found[0][0], "files": found[0][3], "serial_cli_ms": serial * 1e3}
    return result


def measure(entry, options):
    entry = Path(entry)
    report = {"entry": str(entry), "same_program": {}, "memory": {}}
    expected, _, _ = load(entry)
    for workers in options.workers:
        program, _, used = load(entry, workers)
        report["same_program"][workers] = difference(expected, program) is None and used["workers"] > 0
    gc.disable()  # as in crank build
    report["costs_ms"], rows = costs(entry, min(3, options.runs))
    report["modules"], report["lines"] = len(rows), sum(row["lines"] for row in rows)
    report["bytes"], report["not_guessed"] = sum(row["bytes"] for row in rows), sum(not row["guessed"] for row in rows)
    report["wall"] = wall(entry, (0, *options.workers), options.runs)
    for workers in options.workers: report["memory"][workers] = memory(entry, workers)
    gc.enable()
    if options.artifacts: report["artifacts"] = artifacts(entry, options.workers[-1])
    return report


def main(arguments):
    if arguments[:1] == ["sample"]: return sample(*arguments[1:])
    if arguments[:1] == ["cli"]:
        parser = argparse.ArgumentParser(prog="parallel_parse.py cli")
        parser.add_argument("--workers", type=int, default=2)
        parser.add_argument("--min-bytes", type=int, default=0)
        parser.add_argument("--force", action="store_true", help="start workers even without a CPU for each")
        parser.add_argument("command", nargs=argparse.REMAINDER)
        options = parser.parse_args(arguments[1:])
        command = options.command[1:] if options.command[:1] == ["--"] else options.command
        if command[:1] == ["build"]: gc.disable()
        import crank
        sys.argv = [str(ROOT / "crank"), *command]
        with installed(options.workers, options.min_bytes):
            if not options.force: return crank.run()
            with forced(options.workers): return crank.run()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("entries", nargs="+")
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2])
    parser.add_argument("--runs", type=int, default=7)
    parser.add_argument("--artifacts", action="store_true", help="also compare what the command line writes")
    parser.add_argument("--json", type=Path)
    options = parser.parse_args(arguments)
    if min(options.workers) < 1 or options.runs < 1: parser.error("--workers and --runs must be positive")
    allowed = parallel_parse.usable_workers(MAX_WORKERS)
    print(f"CPUs allow {allowed} workers here (quota {parallel_parse._quota()}); the numbers asked for are started anyway")
    reports, failed = [], False
    with forced(max(options.workers)):
        for entry in options.entries:
            report = measure(entry, options)
            reports.append(report)
            failed |= not all(report["same_program"].values()) or not all(x["same"] for x in report.get("artifacts", {}).values())
            print(f"\n{entry}: {report['modules']} modules, {report['lines']} lines, {report['bytes']} bytes, same program {report['same_program']}")
            print("  costs, CPU ms:", ", ".join(f"{name} {value:.1f}" for name, value in report["costs_ms"].items()))
            for arm, row in report["wall"].items():
                print(f"  {arm} workers:", ", ".join(f"{name} {value:.2f}" if name == "speedup" else f"{name} {value:.0f}" for name, value in row.items()))
            print("  memory:", report["memory"])
            for name, value in report.get("artifacts", {}).items():
                print(f"  {name}: same {value['same']}, status {value['status']}, {len(value['files'])} files, serial command {value['serial_cli_ms']:.0f} ms")
    if options.json: options.json.write_text(json.dumps(reports, indent=2) + "\n")
    return 1 if failed else 0


if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
