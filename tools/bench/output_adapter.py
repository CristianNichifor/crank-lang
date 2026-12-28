"""Measure checked direct and specialized writes to caller-owned storage in Linux x64 CI."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
from statistics import median
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from tools.bench.benchmark_streaming import ALLOC_BUILD, allocation_totals

FIXTURE = ROOT / "tests/fixtures/output-adapter.crk"
ARMS = ("direct", "specialized")
BUILD_FLAGS = ["--target", "native", "--release", "--native-lto", "none"]
BLOCK, ROUNDS = 4096, 16384
# Each round increments exactly one byte without wrapping. The sum of the
# destination bytes must therefore grow by one each time.
CHECKSUM = ROUNDS * (ROUNDS + 1) // 2


def sources():
    body = FIXTURE.read_text(encoding="utf-8")
    call = "try io_sink.write_all(mut target, source)"
    direct = "assert_equal(try io_sink.Sink.write(mut target, source), source.len)"
    if body.count(call) != 1 or f"[{BLOCK}]u8" not in body or f"0..{ROUNDS} {{" not in body:
        raise ValueError("update the comparison to match the output fixture")
    return {"direct": body.replace(call, direct), "specialized": body}


def build(source, folder, *, allocation=False):
    compiler = [sys.executable, "-I", "-S", "-c", ALLOC_BUILD] if allocation else [sys.executable, ROOT / "crank"]
    subprocess.run([*compiler, "build", source, *BUILD_FLAGS, "-o", folder], cwd=ROOT, timeout=120, check=True)
    return folder / "program"


def sample(program, *, profile=None):
    env = os.environ.copy()
    env.pop("UNI_ALLOC_PROFILE_OUT", None)
    if profile is not None:
        env["UNI_ALLOC_PROFILE_OUT"] = str(profile)
    result = subprocess.run([program], text=True, capture_output=True, env=env, check=True, timeout=30)
    fields = result.stdout.split()
    if result.stderr or len(fields) != 2 or int(fields[0]) != CHECKSUM or int(fields[1]) <= 0:
        raise ValueError(f"invalid memory output sample: {result.stdout!r} {result.stderr!r}")
    return int(fields[1])


def code_metrics(program):
    # Count static sites in the whole .text section, including startup code.
    # An indirect call here need not be a dispatch in the writer.
    sections = subprocess.check_output(["size", "-A", program], text=True, timeout=30)
    text_size, = [int(line.split()[1]) for line in sections.splitlines() if line.split()[:1] == [".text"]]
    assembly = subprocess.check_output(["objdump", "-d", "--no-show-raw-insn", "-j", ".text", program],
                                       text=True, timeout=30)
    calls = re.findall(r"^\s*[0-9a-f]+:\s+callq?\s+\*", assembly, re.MULTILINE)
    return {"text_bytes": text_size, "indirect_call_sites": len(calls)}


def measure(root):
    programs, paths, costs = {}, {}, {}
    for arm, body in sources().items():
        folder = root / arm
        folder.mkdir()
        source = folder / "main.crk"
        source.write_text(body, encoding="utf-8")
        paths[arm] = source
        programs[arm] = build(source, folder / "release")
        costs[arm] = code_metrics(programs[arm])
        sample(programs[arm])  # One untimed warmup per arm.

    pairs = []
    for index in range(8):
        order = ARMS if index % 2 == 0 else ARMS[::-1]
        elapsed = {arm: sample(programs[arm]) for arm in order}
        pairs.append({"order": list(order), "elapsed_ns": elapsed,
                      "specialized_over_direct": elapsed["specialized"] / elapsed["direct"]})

    for arm in ARMS:
        seconds = median(pair["elapsed_ns"][arm] for pair in pairs) / 1e9
        costs[arm]["median_mib_per_second"] = BLOCK * ROUNDS / (1024 * 1024) / seconds
        profile = root / arm / "allocation.txt"
        sample(build(paths[arm], profile.parent / "instrumented", allocation=True), profile=profile)
        costs[arm]["allocation_profile"] = allocation_totals(profile.read_text().split())

    ratios = [pair["specialized_over_direct"] for pair in pairs]
    return {"schema": "crank.output-adapter.v1", "build_flags": BUILD_FLAGS,
            "block_bytes": BLOCK, "blocks": ROUNDS, "checksum": CHECKSUM,
            "scope": "Native memory writes plus checksum, one warmup, whole-program .text, separate allocation builds",
            "arms": costs, "pairs": pairs, "elapsed_ratio": {"median": median(ratios), "min": min(ratios), "max": max(ratios)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true" or sys.platform != "linux" or platform.machine() != "x86_64":
        parser.error("this comparison runs on Linux x64 GitHub Actions")
    with tempfile.TemporaryDirectory() as work:
        report = measure(Path(work))
    report.update(revision=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                  host=platform.platform(), clang=subprocess.check_output(["clang", "--version"], text=True).splitlines()[0])
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["arms"], indent=2))
    if any(row["allocation_profile"]["allocations"] for row in report["arms"].values()):
        raise SystemExit("memory output unexpectedly allocated storage")


if __name__ == "__main__":
    main()
