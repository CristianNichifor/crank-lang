#!/usr/bin/env python3
"""Pair hosted Linux gzip and SQLite streaming runs from two checkouts."""

import argparse
from contextlib import closing, nullcontext
from dataclasses import dataclass
import gzip
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
MIB = 1 << 20
ADDRESS_LIMIT = 24 * MIB
CHUNK = 64 * 1024
ROUNDS = 2
ARMS = ("base", "candidate")
WORKLOADS = {
    "gzip-compress": "gzip_tool",
    "gzip-expand": "gzip_tool",
    "sqlite-batch": "sqlite_store",
}
ALLOC_BUILD = """
import gc
import os
import sys
gc.disable()
sys.path.insert(0, os.getcwd())
from crank_lang.backends.c import backend
backend.NATIVE_ALLOC_PROFILE = True
import crank
crank.run()
"""


@dataclass(frozen=True)
class Case:
    workload: str
    scale: int
    source: Path
    raw: Path
    rows: int = 0


def sqlite_rows(count):
    for index in range(count):
        key = f"key{index:08d}".encode("ascii")
        yield b"items", key, b"\0\xff\t" * 330 + key


def fixtures(folder, *, gzip_blocks=4 * MIB // CHUNK, rows=4096):
    for scale in (1, 10):
        raw = folder / f"source-{scale}"
        compressed = raw.with_suffix(".gz")
        block = bytes(range(256)) * (CHUNK // 256)
        with raw.open("wb") as plain, compressed.open("wb") as packed:
            with gzip.GzipFile(filename="", mode="wb", fileobj=packed, compresslevel=0, mtime=0) as reference:
                for _ in range(gzip_blocks * scale):
                    plain.write(block)
                    reference.write(block)
        yield Case("gzip-compress", scale, raw, raw)
        yield Case("gzip-expand", scale, compressed, raw)
        batch = folder / f"batch-{scale}"
        with batch.open("wb") as output:
            for table, key, value in sqlite_rows(rows * scale):
                output.write(b"put\t" + b"\t".join((table, key, value)) + b"\n")
        yield Case("sqlite-batch", scale, batch, batch, rows * scale)


def build(tree, app, folder, *, allocation=False):
    args = ["build", f"applications/{app}/main.crk", "--target", "native", "--release", "-o", str(folder)]
    if app == "sqlite_store":
        args.append("--strict-unsafe")
    command = [sys.executable, "-I", "-S", "-c", ALLOC_BUILD] if allocation else [sys.executable, tree / "crank"]
    subprocess.run([*command, *args], cwd=tree, check=True, timeout=600)
    return folder / "program"


def same_bytes(actual, expected):
    while chunk := expected.read(CHUNK):
        if actual.read(len(chunk)) != chunk:
            raise ValueError("output bytes differ from the reference")
    if actual.read(1):
        raise ValueError("output has extra bytes")


def validate(case, folder):
    if case.workload == "sqlite-batch":
        database = folder / "output.db"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT name, key, value FROM entries ORDER BY name, key")
            for index, expected in enumerate(sqlite_rows(case.rows)):
                if rows.fetchone() != expected:
                    raise ValueError(f"database row {index + 1} differs from the reference")
            if rows.fetchone() is not None:
                raise ValueError("database has extra rows")
    else:
        open_output = gzip.open if case.workload == "gzip-compress" else Path.open
        with open_output(folder / "output", "rb") as actual, case.raw.open("rb") as expected:
            same_bytes(actual, expected)


def allocation_totals(fields):
    if fields[:2] != ["uni-alloc-profile", "1"] or len(fields) != 10 or any(
        not field.isascii() or not field.isdecimal() for field in fields[2:]
    ):
        raise ValueError("unrecognized Crank allocation profile")
    system_count, system_bytes, system_frees, arena_count, arena_bytes, arena_frees, peak, live = map(int, fields[2:])
    return {
        "allocations": system_count + arena_count,
        "bytes_allocated": system_bytes + arena_bytes,
        "frees": system_frees + arena_frees,
        "peak_live_bytes": peak,
        "live_bytes_at_exit": live,
    }


def run_case(case, program, folder, *, allocation=False):
    input_stream = nullcontext(subprocess.DEVNULL)
    if case.workload == "gzip-compress":
        args = ["compress", "--level", "0", case.source, "output"]
    elif case.workload == "gzip-expand":
        args = ["expand", case.source, "output"]
    else:
        args = ["output.db", "batch"]
        input_stream = case.source.open("rb")

    environment = os.environ.copy()
    environment.pop("UNI_ALLOC_PROFILE_OUT", None)
    timed = ["/usr/bin/time", "-f", "%M", "-o", "rss"]
    if allocation:
        environment["UNI_ALLOC_PROFILE_OUT"] = str(folder / "allocations")
        timed = []
    limit = f"{ADDRESS_LIMIT}:{ADDRESS_LIMIT}"
    command = [*timed, "prlimit", f"--as={limit}", "--", program, *args]

    with input_stream as stdin:
        start = perf_counter()
        result = subprocess.run(command, cwd=folder, stdin=stdin, capture_output=True, env=environment, timeout=120)
        seconds = perf_counter() - start
    if result.returncode or result.stdout or result.stderr:
        raise ValueError(f"exit {result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}")
    validate(case, folder)
    if allocation:
        return allocation_totals((folder / "allocations").read_text().split())
    rss_kib = int((folder / "rss").read_text())
    if rss_kib <= 0 or seconds <= 0:
        raise ValueError("missing elapsed time or peak RSS measurement")
    input_bytes = case.source.stat().st_size
    return {"seconds": seconds, "input_mib_per_second": input_bytes / MIB / seconds, "peak_rss_kib": rss_kib}


def run_pairs(trees, scratch):
    builds = {}
    for arm, tree in trees.items():
        for app in dict.fromkeys(WORKLOADS.values()):
            for allocation in (False, True):
                folder = scratch / f"{arm}-{app}-{'allocation' if allocation else 'release'}"
                builds[arm, app, allocation] = build(tree, app, folder, allocation=allocation)

    def sample(case, arm, *, allocation=False):
        program = builds[arm, WORKLOADS[case.workload], allocation]
        mode = "allocation" if allocation else "timed"
        try:
            with tempfile.TemporaryDirectory(dir=scratch) as folder:
                return run_case(case, program, Path(folder), allocation=allocation)
        except (EOFError, OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"{arm} {case.workload} at {case.scale}x ({mode}): {error}") from error

    results = []
    for case in fixtures(scratch):
        result = {
            "workload": case.workload,
            "scale": case.scale,
            "input_bytes": case.source.stat().st_size,
            "uncompressed_or_batch_bytes": case.raw.stat().st_size,
            "rounds": [],
        }
        if case.rows:
            result["expected_rows"] = case.rows
        for index in range(ROUNDS):
            order = ARMS if index % 2 == 0 else ARMS[::-1]
            result["rounds"].append({"order": list(order), "samples": {arm: sample(case, arm) for arm in order}})
        result["allocations"] = {arm: sample(case, arm, allocation=True) for arm in ARMS}
        results.append(result)
    return results


def describe_tree(tree):
    result = subprocess.run(["git", "rev-parse", "--show-toplevel", "HEAD"], cwd=tree, capture_output=True, text=True)
    lines = result.stdout.splitlines()
    revision = lines[1] if result.returncode == 0 and len(lines) == 2 and Path(lines[0]).resolve() == tree else None
    return {"path": str(tree), "revision": revision}


def summary(report):
    lines = [
        "# Paired native streaming benchmark",
        "",
        f"Base `{report['trees']['base']['revision'] or report['trees']['base']['path']}` and "
        f"candidate `{report['trees']['candidate']['revision'] or report['trees']['candidate']['path']}`.",
        "",
        "Two release runs per arm in alternating order. Throughput uses submitted input bytes and "
        "wall time including process launch. RSS is the maximum of the two runs. "
        "Each process completed under a 24 MiB address-space limit.",
        "",
        "Independent checks compare gzip output with Python gzip and the raw source, "
        "and read every imported row with Python sqlite3.",
        "",
        "Allocation counts, cumulative bytes and peak live bytes come from a separate run per arm. "
        "These counters cover the Crank runtime. Process RSS and the address-space limit also cover SQLite's allocator.",
        "",
        "| Workload | Input | Arm | Median MiB/s (range) | Peak RSS (KiB) | Allocations | Allocated bytes | Peak live bytes |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for result in report["results"]:
        for arm in ARMS:
            samples = [round_["samples"][arm] for round_ in result["rounds"]]
            rates = [sample["input_mib_per_second"] for sample in samples]
            rss = max(sample["peak_rss_kib"] for sample in samples)
            allocation = result["allocations"][arm]
            lines.append(
                f"| {result['workload']} | {result['scale']}× | {arm} | "
                f"{median(rates):.2f} ({min(rates):.2f}–{max(rates):.2f}) | {rss} | "
                f"{allocation['allocations']} | {allocation['bytes_allocated']} | {allocation['peak_live_bytes']} |"
            )
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=Path, help="Checkout of the baseline revision")
    parser.add_argument("--output-dir", required=True, type=Path, help="Directory for results.json and summary.md")
    args = parser.parse_args(argv)
    if sys.platform != "linux" or not Path("/usr/bin/time").is_file() or not shutil.which("prlimit"):
        parser.error("this benchmark requires hosted Linux, GNU /usr/bin/time and prlimit")
    trees = {"base": args.base.resolve(), "candidate": ROOT}
    if trees["base"] == ROOT or not (trees["base"] / "crank").is_file():
        parser.error("--base must be a separate Crank checkout")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output_dir.resolve()) as folder:
        report = {
            "schema": "crank.streaming.v1",
            "host": {"os": sys.platform, "architecture": platform.machine()},
            "trees": {arm: describe_tree(tree) for arm, tree in trees.items()},
            "address_space_limit_bytes": ADDRESS_LIMIT,
            "results": run_pairs(trees, Path(folder)),
        }
        (args.output_dir / "results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        (args.output_dir / "summary.md").write_text(summary(report), encoding="utf-8")


if __name__ == "__main__":
    main()
