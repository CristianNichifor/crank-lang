"""Hosted comparison of the native log-summary CLI with word and 128-bit service scans."""
import argparse
import json
from pathlib import Path
import random
from statistics import median
import subprocess
import sys
import tempfile
import time

from tools.bench import benchmark_programs as programs, simd_scan as scan


APP = scan.tasks.ROOT / "applications/log_summary"
FLAGS = ("--target", "native", "--release")
# Alternate pair order and reverse the first executable within each pair.
# The two control labels run the exact same word binary.
PASSES = (
    ("word", "simd128", "control_a", "control_b"),
    ("control_b", "control_a", "simd128", "word"),
    ("simd128", "word", "control_b", "control_a"),
    ("control_a", "control_b", "word", "simd128"),
)


def vector_entry(source, kernel):
    """Reuse the checked scan measured in the packed-field trial."""
    signature = "fn visible_end(comptime N: usize,"
    if kernel.count(signature) != 1:
        raise ValueError("expected one visible_end implementation")
    start = kernel.index(signature)
    helper = kernel[start:kernel.index("\n}\n", start) + 2]
    replacements = (
        ('import "core:bytes"', 'import "base:simd"\nimport "core:simd_mask"\nimport "core:simd_slice"'),
        ("fn name_end(", helper + "\n\nfn name_end("),
        ("let at = bytes.visible_ascii_end(line, from)",
         "let at = visible_end(16, line, from) catch fail Error.BadService"),
    )
    for before, after in replacements:
        if source.count(before) != 1:
            raise ValueError(f"expected exactly one {before} in entry.crk")
        source = source.replace(before, after)
    return source


def prepare(root):
    entry = (APP / "entry.crk").read_bytes()
    newline = "\r\n" if b"\r\n" in entry else "\n"
    candidate = vector_entry(entry.decode().replace("\r\n", "\n"), scan.SOURCE.read_text())
    candidate = candidate.replace("\n", newline).encode()
    main = (APP / "main.crk").read_bytes()
    sources = {}
    for arm, text in (("word", entry), ("simd128", candidate)):
        folder = root / arm / "applications/log_summary"
        folder.mkdir(parents=True)
        (folder / "entry.crk").write_bytes(text)
        sources[arm] = folder / "main.crk"
        sources[arm].write_bytes(main)
    return sources


def build(root):
    paths, builds = {}, {}
    for arm, source in prepare(root).items():
        output = root / arm / "out"
        subprocess.run([sys.executable, scan.tasks.ROOT / "crank", "build", source, *FLAGS, "-o", output],
                       cwd=root / arm, check=True, timeout=180)
        paths[arm] = output / "program"
        binary = paths[arm].read_bytes()
        builds[arm] = {"program_sha256": programs.digest(binary), "program_bytes": len(binary),
                       "entry_sha256": programs.digest(source.with_name("entry.crk").read_bytes()),
                       "main_sha256": programs.digest(source.read_bytes())}
    if builds["word"]["program_sha256"] == builds["simd128"]["program_sha256"]:
        raise ValueError("word and SIMD builds yielded identical executables")
    return paths, builds


def boundary_case():
    # Keep one service per length. Exercise multiple vector blocks, scalar
    # tails, the 64-byte limit, and malformed bytes within service names.
    rng = random.Random(programs.SEED + 3)
    services = [b"a" * n for n in (1, 7, 8, 15, 16, 17, 31, 32, 33, 47, 48, 49, 63, 64, 65)]
    services += [b"b" * n + b"\x80" for n in (15, 16, 31, 32, 63)]
    return programs.log_case("boundaries", b"".join(
        b"2026-12-12T13:37:00Z INFO " + rng.choice(services) + rng.choice((b" ", b"\t")) + b"31 ok\n"
        for _ in range(20000)))


def execute(path, stdin, case):
    with stdin.open("rb") as stream:
        start = time.perf_counter_ns()
        run = subprocess.run([path], stdin=stream, capture_output=True, timeout=60)
        elapsed = time.perf_counter_ns() - start
    programs.check_outcome(case, run.returncode, run.stdout, str(path), run.stderr)
    if run.stderr or elapsed <= 0:
        raise ValueError(f"{case.name}: unexpected stderr or invalid time: {run.stderr[:300]!r}")
    return elapsed


def compare(samples, first, second):
    a, b = samples[first], samples[second]
    ratios = [x / y for x, y in zip(a, b, strict=True)]
    return {"first_ms": median(a) / 1e6, "second_ms": median(b) / 1e6,
            "paired_speedup": median(ratios), "second_wins": sum(x > 1 for x in ratios)}


def measure(paths, root, smoke):
    cases = [*programs.log_summary(), boundary_case()]
    timed = (*programs.SIZES, "boundaries")
    passes = PASSES * (1 if smoke else 3)
    inputs, results = {}, {}
    for case in cases:
        stdin = root / case.name
        stdin.write_bytes(case.data)
        inputs[case.name] = {"bytes": len(case.data), "input_sha256": programs.digest(case.data),
                             "stdout_sha256": programs.digest(case.stdout), "status": case.status}
        for path in paths.values():
            execute(path, stdin, case)
    executables = dict(paths, control_a=paths["word"], control_b=paths["word"])
    for case in cases:
        if case.name not in timed:
            continue
        stdin = root / case.name
        samples = {arm: [] for arm in executables}
        for order in passes:
            for arm in order:
                samples[arm].append(execute(executables[arm], stdin, case))
        if programs.digest(stdin.read_bytes()) != inputs[case.name]["input_sha256"]:
            raise ValueError(f"{case.name}: input changed during comparison")
        results[case.name] = {"samples_ns": samples, "word_over_simd": compare(samples, "word", "simd128"),
                              "same_binary": compare(samples, "control_a", "control_b")}
    return {"inputs": inputs, "orders": passes, "cases": results, "smoke": smoke}


def summary(report):
    host = report["runner"]
    lines = ["## Native log-summary service scans", "",
             f"{host['architecture']} · {host['cpu_model']} · {host['revision']}",
             "Wall time includes starting a process and reading a file through stdin. "
             "Median paired word/SIMD above one favors SIMD. Both controls use the word executable."]
    if report["smoke"]:
        lines += ["", "Smoke only. Repeat manually before drawing conclusions."]
    lines += ["", "| Input | Word ms | SIMD ms | Word/SIMD | SIMD wins | Control A/B |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for name, result in report["cases"].items():
        pair = result["word_over_simd"]
        lines.append(f"| {name} | {pair['first_ms']:.3f} | {pair['second_ms']:.3f} | "
                     f"{pair['paired_speedup']:.3f}× | {pair['second_wins']}/{len(report['orders'])} | "
                     f"{result['same_binary']['paired_speedup']:.3f}× |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(argv)
    if not scan.tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    with tempfile.TemporaryDirectory(prefix="log-scan-") as work:
        paths, builds = build(Path(work))
        report = measure(paths, Path(work), args.smoke)
    report.update(format="crank.simd-scan.log.v1", builds=builds, flags=FLAGS, runner=scan.tasks.runner(),
                  clang=subprocess.check_output(["clang", "--version"], text=True, timeout=15).splitlines()[0])
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    with args.summary.open("a") as out:
        out.write(summary(report))


if __name__ == "__main__":
    main()
