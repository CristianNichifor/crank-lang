"""Measure portable 64-byte newline scans against narrower and grouped controls."""
import argparse
import ctypes
import hashlib
import json
from pathlib import Path
import tempfile
import time

from tools.bench import simd_scan as scan, simd_scan_pairs as pairs, simd_timing as timing
from tools.bench.simd_scan_capture import capture


SOURCE = scan.tasks.ROOT / "benchmarks/simd-wide/main.crk"
ARMS = ("scalar", "128", "256", "4x128", "2x256", "wide")
KINDS = ("count", "mask")
EXPORTS = tuple(f"{kind}_{arm}" for kind in KINDS for arm in ARMS)
# Two repeats of the same 256 function expose timing variation in both groups.
CONTROLS = ("control_a", "control_b")
BUFFERS = ((67, False), (64 * 1024, False), (4 * 1024 * 1024 + 3, True))


def preflight(functions):
    count = 0
    for data in scan.record_probes(b"\n"):
        storage = ctypes.create_string_buffer(b"\n" + data + b"\n")
        address = ctypes.addressof(storage) + 1
        expected = data.count(b"\n")
        for name, function in functions.items():
            scan.verify(name, len(data), expected, function(address, len(data)))
        if storage.raw != b"\n" + data + b"\n\0":
            raise ValueError("scan modified its preflight buffer")
        count += 1
    return count


def pass_orders():
    # Keep a count and materialized comparison in each pass. Alternate which
    # family runs first, reversing it for each label on the next rotation.
    labels = ARMS + CONTROLS
    result = []
    for i, order in enumerate(timing.orders(labels, cycles=3)):
        families = KINDS if (i + i // len(labels)) % 2 == 0 else KINDS[::-1]
        result.append([f"{kind}_{arm}" for kind in families for arm in order])
    return result


def compare(functions, address, size, expected, orders):
    for name in EXPORTS:
        scan.verify(name, size, expected, functions[name](address, size))
    wall = {label: [] for label in orders[0]}
    cpu = {label: [] for label in orders[0]}
    for order in orders:
        for label in order:
            function = functions[label]
            start_cpu = time.process_time_ns()
            start = time.perf_counter_ns()
            result = function(address, size)
            elapsed = time.perf_counter_ns() - start
            used = time.process_time_ns() - start_cpu
            scan.verify(label, size, expected, result)
            wall[label].append(elapsed)
            cpu[label].append(used)
    rows = {}
    for label, samples in wall.items():
        kind, arm = label.split("_", 1)
        baseline = f"{kind}_256"
        row = {"export": baseline if arm in CONTROLS else label,
               "wall_ns": timing.stats(samples), "cpu_ns": timing.stats(cpu[label]),
               "vs_256": timing.paired(wall[baseline], samples)}
        if kind == "count" and arm in ARMS:
            row["vs_materialized"] = timing.paired(wall[f"mask_{arm}"], samples)
        if arm == "wide":
            row["vs_grouped"] = timing.paired(wall[f"{kind}_2x256"], samples)
        rows[label] = row
    return rows


def measure(library):
    functions = scan.slice_exports(library, EXPORTS, ctypes.c_uint64)
    checks = preflight(functions)
    for kind in KINDS:
        for control in CONTROLS:
            functions[f"{kind}_{control}"] = functions[f"{kind}_256"]
    orders = pass_orders()
    cases = []
    for address, data, answers in scan.record_inputs(BUFFERS, scan.OFFSETS):
        rows = compare(functions, address, len(data), answers["newline"], orders)
        if ctypes.string_at(address, len(data)) != data:
            raise ValueError("scan modified its input")
        cases.append({"bytes": len(data), "address_mod_64": address % 64,
                      "input_sha256": hashlib.sha256(data).hexdigest(),
                      "verified_newlines": answers["newline"], "rows": rows})
    return {"format": "crank.simd-scan.wide.v1", "preflight_cases": checks,
            "orders": orders, "cases": cases}


def collect(output):
    runner = timing.runner()
    source_digest = pairs.digest(SOURCE)
    with tempfile.TemporaryDirectory(prefix="simd-wide-") as work:
        folder = Path(work) / "native"
        scan.tasks.invoke([*scan.tasks.CRANK, "build", SOURCE, *pairs.FLAGS, "-o", folder],
                          time.monotonic() + 120, 120)
        if source_digest != pairs.digest(SOURCE):
            raise ValueError("wide scan kernel changed during build")
        path = folder / "module.so"
        digest = pairs.digest(path)
        report = measure(ctypes.CDLL(str(path)))
        capture(path, output, digest, EXPORTS)
        report.update(runner=runner, flags=pairs.FLAGS, kernel_sha256=source_digest,
                      module_sha256=digest, module_bytes=path.stat().st_size)
    return report


def summary(report):
    host = report["runner"]
    lines = ["## Portable 64-byte newline comparisons", "",
             f"{host['architecture']} · {host['cpu_model']} · {len(report['orders'])} passes per case",
             "Scalar through Wide show the median paired ratio of 256-bit time to each listed time. "
             "Grouped/Wide directly compares two independent 256-bit loads with one private record. "
             "The control repeats that same 256-bit function twice. Wall time includes one ctypes call. "
             "The portable wide kernel does not require AVX-512.", "",
             "| Family | Bytes | Offset | Scalar | 128 | 4×128 | 2×256 | Wide | Grouped/Wide | Control A/B | Wide median ns | Wide p95 ns |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for case in report["cases"]:
        rows = case["rows"]
        for kind in KINDS:
            wide = rows[f"{kind}_wide"]["wall_ns"]
            grouped = rows[f"{kind}_wide"]["vs_grouped"]["paired_speedup"]
            noise = timing.paired(*(rows[f"{kind}_{key}"]["wall_ns"]["samples"] for key in CONTROLS))
            ratios = " | ".join(f"{rows[f'{kind}_{arm}']['vs_256']['paired_speedup']:.3f}×"
                                for arm in ARMS if arm != "256")
            lines.append(f"| {kind} | {case['bytes']:,} | {case['address_mod_64']} | {ratios} | "
                         f"{grouped:.3f}× | {noise['paired_speedup']:.3f}× | {wide['median']:,.1f} | {wide['p95']:,} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    args = parser.parse_args(argv)
    if not scan.tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    report = collect(args.output)
    (args.output / "wide.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
