"""CrankScope wide-table comparison. Time whole native processes including page generation."""
import argparse
import json
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from tools.bench.crankdb_oracle import expected

LANGUAGES = ("crank", "c", "rust")
PROFILES = {"smoke": 257, "chunk": 65_537, "full": 100_000_000}


def build(directory):
    source = ROOT / "benchmarks" / "bench_wide_htap.crk"
    peers = ROOT / "benchmarks" / "crankdb"
    commands = {
        "crank": [sys.executable, ROOT / "crank", "build", source, "--target", "native",
                  "--release", "-o", directory / "crank"],
        "c": ["clang", "-std=c11", "-O3", "-Wall", "-Wextra", peers / "bench_wide_htap.c",
              "-o", directory / "c"],
        "rust": ["rustc", "--edition=2021", "-C", "opt-level=3", "-C", "overflow-checks=yes",
                 peers / "bench_wide_htap.rs", "-o", directory / "rust"],
    }
    for command in commands.values():
        subprocess.run(command, cwd=ROOT, check=True, timeout=180, stdout=sys.stderr)
    return {"crank": directory / "crank" / "program", "c": directory / "c", "rust": directory / "rust"}


def invoke(binary, data, answer):
    start = time.perf_counter_ns()
    run = subprocess.run([binary], input=data, capture_output=True, timeout=1800)
    elapsed = time.perf_counter_ns() - start
    if answer is None:
        if run.returncode <= 0 or run.stdout:
            raise ValueError(f"{binary.name} did not reject {data!r} cleanly")
    elif run.returncode or run.stdout != answer:
        raise ValueError(f"{binary.name} input {data!r}: status {run.returncode}, expected {answer!r}, "
                         f"received {run.stdout[:240]!r}, stderr {run.stderr[:240]!r}")
    return elapsed


def compare(binaries, rows, repeats):
    # Reject wrong work before timing. A page-boundary case also warms each executable.
    for count in (1, 255, 256, 257):
        answer = expected(count)
        for language in LANGUAGES:
            invoke(binaries[language], f"{count}\n".encode(), answer)
    for data in (b"0\n", b"100000001\n", b"01\n", b"2\n3\n", b"1", b""):
        for language in LANGUAGES:
            invoke(binaries[language], data, None)

    data, answer = f"{rows}\n".encode(), expected(rows)
    samples = []
    for index in range(repeats):
        first = index % len(LANGUAGES)
        order = LANGUAGES[first:] + LANGUAGES[:first]
        samples.append({key: invoke(binaries[key], data, answer) for key in order})
    return {"rows": rows, "columns": 1500, "logical_bytes": rows * 1500 * 8,
            "verified_output": answer.decode("ascii").splitlines(), "rounds_ns": samples,
            "median_ns": {key: median(r[key] for r in samples) for key in LANGUAGES}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--repeats", type=int, choices=(1, 3, 6), default=3)
    args = parser.parse_args(argv)
    if platform.system() != "Linux":
        parser.error("this native comparison currently targets Linux")
    with tempfile.TemporaryDirectory(prefix="crankscope-") as folder:
        result = compare(build(Path(folder)), PROFILES[args.profile], args.repeats)
    result.update(profile=args.profile, machine=platform.machine(), platform=platform.platform(),
                  measurement="native process including generation, filter, scan and output",
                  python=platform.python_version())
    for tool in ("clang", "rustc"):
        result[tool] = subprocess.check_output([tool, "--version"], text=True).splitlines()[0]
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
