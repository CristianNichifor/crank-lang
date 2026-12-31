"""Hosted Linux comparison of ASCII, newline and delimiter scans in one native Crank library."""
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
LONG_EXPORTS = ("long_word", "long_128", "long_256", "long_4x128")
NEWLINE_EXPORTS = ("newline_scalar", "newline_128", "newline_256", "newline_4x128",
                   "newline_count_128", "newline_count_256")
SPLIT_EXPORTS = ("split_scalar", "split_128", "split_256", "split_4x128")
RECORD_EXPORTS = NEWLINE_EXPORTS + SPLIT_EXPORTS
RECORD_GROUPS = {"newline": NEWLINE_EXPORTS, "split": SPLIT_EXPORTS}
OFFSETS = (0, 1, 15, 31, 63)
# All cases examine the full input. In the last case the stop lies in the tail.
BUFFERS = ((64 * 1024, False), (4 * 1024 * 1024, False), (4 * 1024 * 1024 + 3, True))


def pass_order(names, turn):
    # A full rotation balances positions and all ordered neighbours.
    offsets = {4: (0, 1, 3, 2), 6: (0, 1, 5, 2, 4, 3)}[len(names)]
    return [names[(turn + offset) % len(names)] for offset in offsets]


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
        order = pass_order(EXPORTS, turn)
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


def long_case(functions, data, last_stop, orders):
    # All four exports get exactly the same bytes at exactly the same address.
    address, size = ctypes.addressof(data), len(data)
    ctypes.memset(data, ord("A"), size)
    # A full-length result alone would accept a function returning data.len.
    data[63] = ord(" ")
    for name in LONG_EXPORTS:
        verify(name, size, 63, functions[name](address, size))
    data[63] = ord("A")
    if last_stop:
        data[-1] = 255
    expected = size - int(last_stop)
    return {"bytes": size, "address_mod_64": address % 64, "last_stop": last_stop,
            "verified_prefix": expected,
            "rows": timed_buffer(functions, LONG_EXPORTS, address, size, expected, orders)}


def buffer_samples(functions, names, address, size, expected, orders):
    for name in names:
        verify(name, size, expected, functions[name](address, size))
    samples = {name: [] for name in names}
    for order in orders:
        for name in order:
            function = functions[name]
            start = time.perf_counter_ns()
            actual = function(address, size)
            elapsed = time.perf_counter_ns() - start
            verify(name, size, expected, actual)
            if elapsed <= 0:
                raise ValueError(f"nonpositive duration for {name}")
            samples[name].append(elapsed)

    return samples


def timed_buffer(functions, names, address, size, expected, orders):
    samples = buffer_samples(functions, names, address, size, expected, orders)
    rows = {}
    wins = "faster_than_word" if names == LONG_EXPORTS else "faster_than_scalar"
    for name, times in samples.items():
        ratios = [a / b for a, b in zip(samples[names[0]], times, strict=True)]
        rows[name] = {"samples_ns": times, "median_ns": median(times),
                      "median_gib_per_s": median(size * 1e9 / (t * 2**30) for t in times),
                      "paired_speedup": median(ratios), wins: sum(r > 1 for r in ratios)}
    return rows


def slice_exports(library, names, result):
    functions = {}
    for name in names:
        function = getattr(library, name)
        function.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        function.restype = result
        functions[name] = function
    return functions


def measure_long(library):
    functions = slice_exports(library, LONG_EXPORTS, ctypes.c_size_t)
    orders = [pass_order(LONG_EXPORTS, i) for i in range(12)]
    # Allow for up to 63 bytes of padding to align the base and another
    # 63 for the largest offset. Hold the allocation through the final call.
    storage = ctypes.create_string_buffer(max(size for size, _ in BUFFERS) + 126)
    padding = (-ctypes.addressof(storage)) % 64
    cases = []
    for size, stop in BUFFERS:
        for offset in OFFSETS:
            data = (ctypes.c_ubyte * size).from_buffer(storage, padding + offset)
            cases.append(long_case(functions, data, stop, orders))
    return {"format": "crank.simd-scan.long.v1", "orders": orders, "cases": cases}


def record_answers(data):
    return {"newline": data.count(b"\n"),
            "split": sum(i for i, byte in enumerate(data, 1) if byte == ord(","))}


def record_probes(delimiter):
    # Every possible tail up to a full 64-byte group, plus both sides of
    # the group boundary. Include adjacent, mixed, zero and dense matches.
    for size in range(66):
        plain = b"x" * size
        probes = (plain, delimiter * size, (delimiter + plain)[:size], (plain + delimiter)[1:],
                  (b",x\n" * 22)[:size])
        yield from dict.fromkeys(probes)
    # A sum over dense hits cannot distinguish two swapped lanes.
    for at in range(128):
        yield b"x" * at + delimiter + b"x" * (127 - at)
    if delimiter == b",":
        yield delimiter * 100_000  # The split checksum exceeds 32 bits.


def check_records(functions):
    count = 0
    for kind, delimiter in (("newline", b"\n"), ("split", b",")):
        for data in record_probes(delimiter):
            # Leave matching bytes just outside the input.
            storage = ctypes.create_string_buffer(delimiter + data + delimiter)
            address = ctypes.addressof(storage) + 1
            expected = record_answers(data)[kind]
            for name in RECORD_GROUPS[kind]:
                verify(name, len(data), expected, functions[name](address, len(data)))
            count += 1
    return count


def record_inputs(buffers, offsets):
    """Reuse one allocation and keep it alive across the calls on each input."""
    storage = ctypes.create_string_buffer(max(size for size, _ in buffers) + 126)
    base = ctypes.addressof(storage)
    aligned = base + (-base) % 64
    # Odd record size cycles both delimiters through every lane.
    record = b"north,west,,42,valid\n"
    for size, _ in buffers:
        data = (record * (size // len(record) + 1))[:size - 2] + b",\n"
        answers = record_answers(data)
        for offset in offsets:
            address = aligned + offset
            ctypes.memmove(address, data, size)
            yield address, data, answers


def measure_records(library):
    functions = slice_exports(library, RECORD_EXPORTS, ctypes.c_uint64)
    checks = check_records(functions)
    orders = {kind: [pass_order(names, i) for i in range(12)]
              for kind, names in RECORD_GROUPS.items()}
    cases = []
    for address, data, answers in record_inputs(BUFFERS, OFFSETS):
        size = len(data)
        for kind, names in RECORD_GROUPS.items():
            rows = timed_buffer(functions, names, address, size, answers[kind], orders[kind])
            cases.append({"kind": kind, "bytes": size, "address_mod_64": address % 64,
                          "verified_result": answers[kind], "rows": rows})
    return {"format": "crank.simd-scan.records.v1", "preflight_cases": checks,
            "orders": orders, "cases": cases}


def collect(smoke, *, long_buffers=False, records=False, capture_dir=None):
    host = tasks.runner()
    with tempfile.TemporaryDirectory(prefix="simd-scan-") as directory:
        folder = Path(directory) / "native"
        tasks.invoke([*tasks.CRANK, "build", SOURCE, "--target", "native", "--release",
                      "--native-artifact", "shared", "-o", folder], time.monotonic() + 120, 120)
        path = folder / "module.so"
        library = ctypes.CDLL(str(path))
        if records:
            report = measure_records(library)
        elif long_buffers:
            report = measure_long(library)
        else:
            report = measure(exports(library), smoke)
            if smoke:
                report["record_preflight_cases"] = check_records(slice_exports(library, RECORD_EXPORTS, ctypes.c_uint64))
        report.update(runner=host, module_bytes=path.stat().st_size,
                      module_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        if capture_dir is not None:
            from tools.bench.simd_scan_capture import capture
            capture(path, capture_dir, report["module_sha256"], EXPORTS + LONG_EXPORTS + RECORD_EXPORTS)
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
        lines += ["", f"PR smoke run. Verified {report['record_preflight_cases']} newline and split cases. "
                  "Use manual dispatch for performance comparisons."]
    lines += ["", "| Export | Median ns/scan | Paired speedup | Faster than word |",
              "| --- | ---: | ---: | ---: |"]
    for name, row in report["rows"].items():
        wins = "—" if name == "scan_word" else f"{row['faster_than_word']}/{passes}"
        lines.append(f"| `{name}` | {row['median_ns_per_scan']:.3f} | {row['paired_speedup']:.3f}× | {wins} |")
    return "\n".join(lines) + "\n"


def long_summary(report):
    host = report["runner"]
    lines = ["## Long visible-ASCII scans", "",
             f"{host['architecture']} · {host['cpu_model']} · {len(report['orders'])} passes per address and size.",
             "Each sample scans a prepared input in one call. Rates include the final stop byte when present. "
             "Ratios are median paired word time divided by candidate time.", "",
             "| Bytes | Address mod 64 | Final byte | Export | Median GiB/s | Paired speedup | Faster than word |",
             "| ---: | ---: | --- | --- | ---: | ---: | ---: |"]
    for case in report["cases"]:
        last = "stop" if case["last_stop"] else "visible"
        for name, row in case["rows"].items():
            wins = "—" if name == "long_word" else f"{row['faster_than_word']}/{len(report['orders'])}"
            lines.append(f"| {case['bytes']:,} | {case['address_mod_64']} | {last} | `{name}` | "
                         f"{row['median_gib_per_s']:.3f} | {row['paired_speedup']:.3f}× | {wins} |")
    return "\n".join(lines) + "\n"


def records_summary(report):
    host = report["runner"]
    lines = ["## Newline counts and split checksums", "",
             f"{host['architecture']} · {host['cpu_model']} · {report['preflight_cases']} preflight cases.",
             "Ratios are median paired scalar time divided by candidate time.", "",
             "| Export | Bytes | Address mod 64 | Verified result | Median GiB/s | Paired speedup | Faster than scalar |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for case in report["cases"]:
        passes = len(report["orders"][case["kind"]])
        for name, row in case["rows"].items():
            wins = "—" if name.endswith("_scalar") else f"{row['faster_than_scalar']}/{passes}"
            lines.append(f"| `{name}` | {case['bytes']:,} | {case['address_mod_64']} | {case['verified_result']:,} | "
                         f"{row['median_gib_per_s']:.3f} | {row['paired_speedup']:.3f}× | {wins} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--smoke", action="store_true")
    modes.add_argument("--long-buffers", action="store_true",
                       help="compare sustained throughput at five verified address offsets")
    modes.add_argument("--records", action="store_true", help="compare newline counts and split checksums")
    parser.add_argument("--capture-dir", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    args = parser.parse_args(argv)
    if not tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    report = collect(args.smoke, long_buffers=args.long_buffers, records=args.records, capture_dir=args.capture_dir)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        render = records_summary if args.records else long_summary if args.long_buffers else summary
        file.write(render(report))


if __name__ == "__main__":
    main()
