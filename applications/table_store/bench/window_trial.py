"""Matched Linux native table_store scans over sequential and strided leaf layouts."""
import argparse
from itertools import combinations, permutations
import json
from pathlib import Path
import statistics
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from applications.table_store import oracle  # noqa: E402
from applications.table_store.bench import measure_scan  # noqa: E402
from tools.bench import task_scaling  # noqa: E402

MEMORY_LIMIT = 8 << 20
ROWS = 96
FANOUT = 128
# None runs an ordinary scan without reserving any frames for a window.
READERS = {None: "cache", 1: "window_1", 4: "window_4", "auto": "window_auto"}
WINDOW_ORDERS = tuple(permutations((1, 4, "auto")))
LAYOUTS = ("sequential", "sparse")


def fixture_bytes(leaves, layout):
    """Keep row order, tree shape and file length fixed. Only physical placement varies."""
    if layout not in LAYOUTS or not 8 <= leaves <= 8192 or leaves % 4:
        raise ValueError("use sequential or sparse with 8 to 8192 leaves in multiples of four")
    stride = 4 if layout == "sparse" else 1
    order = [page for start in range(1, stride + 1) for page in range(start, leaves + 1, stride)]
    pages = [oracle.checkpoint(0, 0, 0)] + [None] * leaves
    children = []
    expected = bytearray()
    for i, number in enumerate(order):
        cells = []
        for row in range(i * ROWS, (i + 1) * ROWS):
            key, value = b"k%09d" % row, b"value-%09d" % row
            if not cells:
                children.append((number, key))
            cells.append(oracle.leaf_cell(key, value))
            expected.extend(key + b"\t" + value + b"\n")
        pages[number] = oracle.seal(oracle.LEAF, number, 0, 1, oracle.tree_body(cells), count=ROWS)
    level = 0
    while len(children) > 1:
        parents = []
        level += 1
        for start in range(0, len(children), FANOUT):
            group = children[start:start + FANOUT]
            cells = [oracle.inner_cell(number, key) for number, key in group]
            parents.append((len(pages), group[0][1]))
            pages.append(oracle.seal(oracle.INNER, len(pages), 0, 1, oracle.tree_body(cells), level, len(cells)))
        children = parents
    root = struct.pack("<IIQ", children[0][0], level, leaves * ROWS)
    table = oracle.leaf_cell(b"items", root)
    pages.append(oracle.seal(oracle.LEAF, len(pages), 0, 1, oracle.tree_body([table]), count=1))
    pages.append(oracle.checkpoint(len(pages), 0, 1, len(pages) - 1, 0, 1))
    return b"".join(pages), bytes(expected)


def check_pages(stats, leaves, layout, width):
    # Sparse visits never reuse a window. Even the last leaf has at least
    # three whole pages behind it (inner root, table names and checkpoint).
    effective = width
    if width == "auto":
        effective = 4 if layout == "sequential" else 1
    fills = leaves // effective if layout == "sequential" else leaves
    fetched = fills * effective
    expected = dict(fills=fills, fetched=fetched, used=leaves, wasted=fetched - leaves, retries=0)
    if stats != expected:
        raise RuntimeError(f"{layout} window {width}: expected {expected}, received {stats}")
    return {**stats, "wasted_bytes": stats["wasted"] * oracle.PAGE}


def scan_command(program, fixture, width):
    flags = [] if width is None else ["--scan-window", str(width)]
    return [program, *flags, fixture.name, "scan", "items"]


def timed_order(index):
    # Reverse every adjacent pair for equal precedence in any even run count.
    # Permute the three windows and alternate the cache between the
    # edge and the middle. Each reader gets each position three times.
    pair = index // 2
    order = list(WINDOW_ORDERS[pair % len(WINDOW_ORDERS)])
    order.insert(pair % 2, None)
    return order if index % 2 == 0 else order[::-1]


def check_corrupt_neighbor(program, folder):
    fixture = folder / "damaged.db"
    data, rows = fixture_bytes(8, "sequential")
    fixture.write_bytes(data[:2 * oracle.PAGE] + bytes(oracle.PAGE) + data[3 * oracle.PAGE:])
    original = measure_scan.sha256(fixture)
    for width in READERS:
        command = scan_command(program, fixture, width)
        limited = subprocess.run([*command, "--limit", "1"], cwd=folder, capture_output=True, check=True)
        if limited.stdout != rows.split(b"\n", 1)[0] + b"\n":
            raise RuntimeError(f"{READERS[width]} failed to skip an unrequested damaged leaf")
        if width is None:
            if limited.stderr:
                raise RuntimeError(f"unexpected cache diagnostics: {limited.stderr!r}")
        else:
            fetched = 4 if width == "auto" else width
            if measure_scan.parse_window(limited.stderr, fetched) != dict(
                    fills=1, fetched=fetched, used=1, wasted=fetched - 1, retries=0):
                raise RuntimeError(f"window {width} miscounted the limited scan")
        if measure_scan.sha256(fixture) != original:
            raise RuntimeError("limited scan modified damaged fixture")
        requested = subprocess.run(command, cwd=folder, capture_output=True)
        if (requested.returncode, requested.stdout, requested.stderr) != (
                2, b"", b"table_store: page 2 is damaged: its checksum is wrong\n"):
            raise RuntimeError(f"{READERS[width]} failed to diagnose the requested damaged leaf")
        if measure_scan.sha256(fixture) != original:
            raise RuntimeError("scan modified damaged fixture")


def measure_layout(program, folder, leaves, layout, runs, fixture_dir=None):
    fixture = (fixture_dir or folder) / f"{layout}.db"
    expected = folder / f"{layout}.out"
    data, rows = fixture_bytes(leaves, layout)
    fixture.write_bytes(data)
    expected.write_bytes(rows)
    digest = measure_scan.sha256(fixture)
    samples = []
    for index in range(-1, runs):
        group = []
        order = READERS if index == -1 else timed_order(index)
        for width in order:
            stats = {}
            command = scan_command(program, fixture, width)
            elapsed = measure_scan.run_scan(command, fixture.parent, expected, fixture, digest,
                                            window=stats, output_dir=folder)
            counts = {} if width is None else check_pages(stats, leaves, layout, width)
            group.append({"reader": READERS[width], "width": width, "wall_ns": elapsed, **counts})
        samples.append(group)
    warmup, *passes = samples
    times = [{sample["reader"]: sample["wall_ns"] for sample in group} for group in passes]
    summaries = {}
    for reader in READERS.values():
        values = [row[reader] for row in times]
        summaries[reader] = {"median_ns": statistics.median(values), "stdev_ns": statistics.stdev(values)}
    comparisons = {}
    for control, candidate in combinations(READERS.values(), 2):
        ratios = [row[control] / row[candidate] for row in times]
        comparisons[f"{control}_over_{candidate}"] = {
            "paired_speedups": ratios, "median_paired_speedup": statistics.median(ratios),
            "candidate_wins": sum(row[candidate] < row[control] for row in times),
        }
    return {"fixture_sha256": digest, "fixture_bytes": len(data), "stdout_sha256": measure_scan.sha256(expected),
            "stdout_bytes": len(rows), "warmup": warmup, "passes": passes, "summary": summaries,
            "comparisons": comparisons}


def filesystem(folder):
    return subprocess.check_output(["stat", "-f", "-c", "%T", folder], text=True).strip()


def measure_filesystem(program, folder, leaves, runs, fixture_dir):
    cases = {layout: measure_layout(program, folder, leaves, layout, runs, fixture_dir) for layout in LAYOUTS}
    if len({(case["stdout_sha256"], case["fixture_bytes"]) for case in cases.values()}) != 1:
        raise RuntimeError("layouts differ in expected output or file size")
    return {"filesystem": filesystem(fixture_dir), "cases": cases}


def check_matched_inputs(first, second):
    for layout in LAYOUTS:
        for field in ("fixture_sha256", "stdout_sha256"):
            if first["cases"][layout][field] != second["cases"][layout][field]:
                raise RuntimeError(f"{layout} {field} changed between filesystems")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--leaves", type=int, default=2048)
    parser.add_argument("--runs", type=int, default=12)
    parser.add_argument("--also-tmpfs", action="store_true", help="repeat with input files in /dev/shm")
    args = parser.parse_args()
    if not 8 <= args.leaves <= 8192 or args.leaves % 4:
        parser.error("--leaves must be a multiple of four between 8 and 8192")
    if not 2 <= args.runs <= 40 or args.runs % 2:
        parser.error("--runs must be even and between 2 and 40")
    folder = args.folder.resolve()
    folder.mkdir(parents=True)
    target = folder / "native"
    flags = ["--release", "--target", "native", "--memory-limit", str(MEMORY_LIMIT)]
    subprocess.run([sys.executable, ROOT / "crank", "build", Path(__file__).resolve().parents[1] / "main.crk",
                    *flags, "-o", target], cwd=ROOT, check=True, stdout=sys.stderr)
    program = target / "program"
    check_corrupt_neighbor(program, folder)
    inputs = {"workspace": measure_filesystem(program, folder, args.leaves, args.runs, folder)}
    if args.also_tmpfs:
        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            if filesystem(tmp) != "tmpfs" or Path(tmp).stat().st_dev == folder.stat().st_dev:
                raise RuntimeError("expected a separate tmpfs in /dev/shm")
            inputs["tmpfs"] = measure_filesystem(program, folder, args.leaves, args.runs, Path(tmp))
            check_matched_inputs(inputs["workspace"], inputs["tmpfs"])
    report = {"schema": "crank.table-store.window.v3", "host": task_scaling.runner(),
              "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
              "clang": subprocess.check_output(["clang", "--version"], text=True).splitlines()[0],
              "flags": flags, "program_sha256": measure_scan.sha256(program), "corrupt_neighbor_checked": True,
              "leaves": args.leaves, "rows_per_leaf": ROWS, "page_bytes": oracle.PAGE,
              "memory_limit_bytes": MEMORY_LIMIT, "runs": args.runs, "inputs": inputs}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
