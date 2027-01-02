"""Benchmark full native scans of one fresh Crank table_store fixture.

    python3 applications/table_store/bench/measure_scan.py FOLDER [KEYS]

Use a new folder for each invocation. Reports JSON to stdout and retains the
fixture, input, expected output and binaries in FOLDER for reproduction.
"""

import argparse
import hashlib
import json
import platform
import random
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CHUNK_SIZE = 1 << 20


def make_workload(folder, keys):
    """Use measure.py's insertion order and values, with an independent sorted model."""
    names = random.Random(1).sample(range(10**12), keys)
    puts = folder / "puts"
    expected = folder / "expected.out"
    with puts.open("wb") as stream:
        for index, name in enumerate(names):
            stream.write(b"put\titems\tkey%012d\tvalue-%d\n" % (name, index))
    with expected.open("wb") as stream:
        for index in sorted(range(keys), key=names.__getitem__):
            stream.write(b"key%012d\tvalue-%d\n" % (names[index], index))
    return puts, expected


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_output(actual, expected, label):
    with actual.open("rb") as got, expected.open("rb") as wanted:
        offset = 0
        while chunk := wanted.read(CHUNK_SIZE):
            if got.read(CHUNK_SIZE) != chunk:
                raise RuntimeError(f"{label}: stdout differs from model in block at byte {offset}")
            offset += len(chunk)
        if got.read(1):
            raise RuntimeError(f"{label}: stdout extends past model at byte {offset}")


def parse_window(data, width):
    match = re.fullmatch(
        rb"table_store: leaf window fills=(\d+) fetched=(\d+) used=(\d+) wasted=(\d+) retries=(\d+)\r?\n",
        data,
    )
    if not match:
        raise RuntimeError(f"missing leaf window statistics: {data!r}")
    fills, fetched, used, wasted, retries = map(int, match.groups())
    # Every successful retry fills just one frame. Only wide reads can retry.
    max_fetched = (fills - retries) * width + retries
    if not (width in (1, 4) and (width == 4 or retries == 0) and retries <= fills
            and 0 < fills <= used <= fetched <= max_fetched and used + wasted == fetched):
        raise RuntimeError(f"inconsistent leaf window statistics: {data!r}")
    return dict(fills=fills, fetched=fetched, used=used, wasted=wasted, retries=retries)


def run_scan(command, folder, expected, fixture, fixture_hash, counter=None, *, window=None, output_dir=None):
    """Time direct child execution, or collect events in a separate invocation."""
    output = (output_dir or folder) / ("counted.out" if counter else "scan.out")
    figures = folder / "scan.events"
    invocation = [counter, figures, *command] if counter else command
    capture = "--scan-window" in command
    check_cache = window is not None and not capture
    with output.open("wb") as sink:
        start = time.perf_counter_ns()
        process = subprocess.run(invocation, cwd=folder, stdin=subprocess.DEVNULL, stdout=sink,
                                 stderr=subprocess.PIPE if capture or check_cache else None)
        elapsed = time.perf_counter_ns() - start
    if sha256(fixture) != fixture_hash:
        raise RuntimeError(f"{command[0]}: fixture contents changed")
    if counter and process.returncode == 125:
        reason = figures.read_text(encoding="utf-8").strip()
        if reason.startswith("error perf_event_open("):
            return {"unavailable": reason.removeprefix("error ")}
    process.check_returncode()
    verify_output(output, expected, command[0])
    if check_cache and process.stderr:
        raise RuntimeError(f"unexpected cache diagnostics: {process.stderr!r}")
    if capture and not counter:
        mode = command[command.index("--scan-window") + 1]
        stats = parse_window(process.stderr, 4 if mode == "auto" else int(mode))
        if window is not None:
            window.update(stats)
    if not counter:
        return elapsed
    return parse_events(figures.read_text(encoding="utf-8"))


def parse_events(report):
    events = {}
    for line in report.splitlines():
        name, _, value = line.partition(" ")
        if value.startswith("unavailable "):
            events[name] = {"unavailable": value.removeprefix("unavailable ")}
        else:
            events[name] = int(value)
    if "instructions" not in events:
        raise RuntimeError("icount output is missing the instructions event")
    return events


def measure(commands, folder, expected, fixture, fixture_hash, counter, runs):
    results = {name: {"wall_ns": [], "counters": []} for name in commands}
    readers = list(commands)
    for name, command in commands.items():
        if "--scan-window" in command:
            stats = results[name]["warmup_leaf_pages"] = {}
            run_scan(command, folder, expected, fixture, fixture_hash, window=stats)
        else:
            run_scan(command, folder, expected, fixture, fixture_hash)
    unavailable = None if counter else "icount requires Linux"
    for round_index in range(runs):
        order = readers if round_index % 2 == 0 else readers[::-1]
        for name in order:
            wall_ns = run_scan(commands[name], folder, expected, fixture, fixture_hash)
            results[name]["wall_ns"].append(wall_ns)
        if unavailable is None:
            for name in order:
                events = run_scan(commands[name], folder, expected, fixture, fixture_hash, counter)
                unavailable = events.get("unavailable")
                results[name]["counters"].append(events)
                if unavailable:
                    break
    for result in results.values():
        result["median_wall_ns"] = statistics.median(result["wall_ns"])
        counts = [
            events["instructions"] for events in result["counters"]
            if isinstance(events.get("instructions"), int)
        ]
        if counts:
            result["median_instructions"] = statistics.median(counts)
    return results, unavailable


def build(folder):
    compiler = folder / "crank"
    compare = folder / "compare"
    subprocess.run(
        [sys.executable, ROOT / "crank", "build", HERE.parent / "main.crk",
         "--release", "--target", "native", "-o", compiler],
        check=True, stdout=sys.stderr,
    )
    subprocess.run(["clang", "-O2", HERE / "compare.c", "-o", compare], check=True)
    counter = None
    if platform.system() == "Linux":
        counter = folder / "icount"
        subprocess.run(["clang", "-O2", ROOT / "tools/icount.c", "-o", counter], check=True)
    return compiler / "program", compare, counter


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("keys", nargs="?", type=positive, default=1_000_000)
    parser.add_argument("--memory", type=positive, default=32,
                        help="Crank batch memory budget in MiB (1 to 32)")
    parser.add_argument("--runs", type=positive, default=5, help="measured runs per reader")
    parser.add_argument("--scan-window", action="store_true",
                        help="also compare native one- and four-page leaf windows")
    parser.add_argument("--wasm", action="store_true", help="also measure Wasm scan readers")
    args = parser.parse_args()
    if args.keys > 10**12:
        parser.error("KEYS must be at most 10**12")
    if args.memory > 32:
        parser.error("--memory must be at most 32")
    folder = args.folder.resolve()
    folder.mkdir(parents=True)
    puts, expected = make_workload(folder, args.keys)
    crank, compare, counter = build(folder)
    fixture = folder / "fixture.db"
    budget = str(args.memory)
    with puts.open("rb") as source:
        subprocess.run(
            [crank, "--memory", budget, fixture.name, "batch"],
            stdin=source, stdout=sys.stderr, cwd=folder, check=True,
        )
    subprocess.run(
        [crank, fixture.name, "compact"], stdin=subprocess.DEVNULL,
        stdout=sys.stderr, cwd=folder, check=True,
    )
    fixture_hash = sha256(fixture)
    commands = {
        "crank": [str(crank), "--memory", budget, fixture.name, "scan", "items"],
        "c_checked": [str(compare), budget, fixture.name, "scan-checked", "items"],
    }
    results, unavailable = measure(
        commands, folder, expected, fixture, fixture_hash, counter, args.runs,
    )
    report = {
        "platform": platform.platform(),
        "processor": platform.processor(),
        "python": platform.python_version(),
        "clang": subprocess.check_output(["clang", "--version"], text=True).splitlines()[0],
        "keys": args.keys,
        "seed": 1,
        "fixture_build": "Crank release batch, then compact",
        "batch_memory_mib": args.memory,
        "scan_pager_budget_kib": 256,
        "runs_per_reader": args.runs,
        "warmups_per_reader": 1,
        "fixture_bytes": fixture.stat().st_size,
        "fixture_sha256": fixture_hash,
        "stdout_bytes": expected.stat().st_size,
        "stdout_sha256": sha256(expected),
        "commands": commands,
        "results": results,
        "counter_unavailable": unavailable,
    }
    if args.scan_window:
        trial = {f"window_{width}": [str(crank), "--scan-window", str(width), *commands["crank"][1:]]
                 for width in (1, 4)}
        samples, status = measure(trial, folder, expected, fixture, fixture_hash, counter, args.runs)
        if samples["window_1"]["warmup_leaf_pages"]["used"] != samples["window_4"]["warmup_leaf_pages"]["used"]:
            raise RuntimeError("leaf windows visited different numbers of compacted leaves")
        report["scan_window"] = {"commands": trial, "results": samples, "counter_unavailable": status}
    if args.wasm:
        sys.path.insert(0, str(ROOT))
        from applications.table_store.bench import scan_wasm

        report["wasm"] = scan_wasm.measure(folder, fixture, fixture_hash, expected, budget, args.runs)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
