"""Hosted Linux comparison of four visible-ASCII scans in one native Crank library."""
import argparse
import ctypes
import hashlib
import json
from pathlib import Path
from statistics import median
import tempfile
import time

from tools.bench import task_scaling as tasks


SOURCE = tasks.ROOT / "benchmarks/simd-scan/main.crk"
EXPORTS = ("scan_word", "scan_128", "scan_256", "scan_4x128")


def checksum(rounds):
    # Multiplication by 33 permutes 0..66. Sum complete cycles directly
    # and walk the remaining prefix lengths by repeated addition.
    cycles, tail = divmod(rounds, 67)
    total = cycles * (66 * 67 // 2)
    length = 0
    for _ in range(tail):
        total += length
        length = (length + 33) % 67
    return total


def exports(library):
    functions = {}
    for name in EXPORTS:
        function = getattr(library, name)
        function.argtypes = [ctypes.c_uint64]
        function.restype = ctypes.c_uint64
        functions[name] = function
    return functions


def verify(name, runs, expected, actual):
    if actual != expected:
        raise ValueError(f"{name}({runs}) returned {actual}, expected {expected}")


def measure(functions, smoke):
    rounds, repeats = (6707, 4) if smoke else (1_005_007, 12)
    # Checking every prefix of the cycle detects a wrong lane even if errors
    # cancel in a whole-cycle sum. The last call warms each full workload.
    checks = [*range(69), 134, rounds]
    for count in checks:
        expected = checksum(count)
        for name in EXPORTS:
            verify(name, count, expected, functions[name](count))

    expected = checksum(rounds)
    samples = {name: [] for name in EXPORTS}
    orders = []
    for turn in range(repeats):
        # Each four-pass block balances positions and all ordered neighbours.
        order = [EXPORTS[(turn + offset) % 4] for offset in (0, 1, 3, 2)]
        orders.append(order)
        for name in order:
            function = functions[name]
            start = time.perf_counter_ns()
            actual = function(rounds)
            elapsed = time.perf_counter_ns() - start
            verify(name, rounds, expected, actual)
            if elapsed <= 0:
                raise ValueError(f"nonpositive duration for {name}")
            samples[name].append(elapsed)

    rows = {}
    for name, times in samples.items():
        ratios = [a / b for a, b in zip(samples["scan_word"], times, strict=True)]
        rows[name] = {"samples_ns": times, "median_ns_per_scan": median(times) / rounds,
                      "paired_speedup": median(ratios), "faster_than_word": sum(r > 1 for r in ratios)}
    return {"smoke": smoke, "rounds": rounds, "verified_sum": expected, "preflight_rounds": checks,
            "orders": orders, "rows": rows}


def collect(smoke):
    host = tasks.runner()
    with tempfile.TemporaryDirectory(prefix="simd-scan-") as directory:
        folder = Path(directory) / "native"
        tasks.invoke([*tasks.CRANK, "build", SOURCE, "--target", "native", "--release",
                      "--native-artifact", "shared", "-o", folder], time.monotonic() + 120, 120)
        path = folder / "module.so"
        library = ctypes.CDLL(str(path))
        report = measure(exports(library), smoke)
        report.update(runner=host, module_bytes=path.stat().st_size,
                      module_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        return report


def summary(report):
    host = report["runner"]
    passes = len(report["orders"])
    lines = ["## Native visible-ASCII scans", "",
             f"{host['architecture']} · {host['cpu_model']} · {passes} passes of {report['rounds']:,} scans "
             f"per export · verified sum {report['verified_sum']:,}", "",
             "Each sample includes stop placement, scanning, restoration and accumulation in a single native call. "
             "Speedup is the median of word time divided by candidate time in each pass. "
             "The grouped case uses four 128-bit blocks."]
    if report["smoke"]:
        lines += ["", "PR smoke run. Use manual dispatch for performance comparisons."]
    lines += ["", "| Export | Median ns/scan | Paired speedup | Faster than word |",
              "| --- | ---: | ---: | ---: |"]
    for name, row in report["rows"].items():
        wins = "—" if name == "scan_word" else f"{row['faster_than_word']}/{passes}"
        lines.append(f"| `{name}` | {row['median_ns_per_scan']:.3f} | {row['paired_speedup']:.3f}× | {wins} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    args = parser.parse_args(argv)
    if not tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    report = collect(args.smoke)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
