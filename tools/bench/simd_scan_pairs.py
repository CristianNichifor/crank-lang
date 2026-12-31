"""Measure identical scan kernels compiled by two revisions on one hosted Linux runner."""
import argparse
import ctypes
import hashlib
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile

from tools.bench import simd_scan as scan, simd_scan_mixed
from tools.bench.simd_scan_capture import capture


SIDES = ("base", "candidate")
FLAGS = ("--target", "native", "--release", "--native-artifact", "shared")


def paired_orders(names, repeats):
    # Compare each export with itself back to back. Alternate the first build
    # every pass and retain the record trial's balanced export order.
    return [[f"{side}/{name}" for name in scan.pass_order(names, turn)
             for side in (SIDES[::-1] if turn % 2 else SIDES)] for turn in range(repeats)]


def paired_rows(names, size, samples):
    rows = {}
    for name in names:
        base, candidate = [samples[f"{side}/{name}"] for side in SIDES]
        ratios = [a / b for a, b in zip(base, candidate, strict=True)]
        rows[name] = {"base_ns": base, "candidate_ns": candidate,
                      "base_gib_per_s": median(size * 1e9 / (t * 2**30) for t in base),
                      "candidate_gib_per_s": median(size * 1e9 / (t * 2**30) for t in candidate),
                      "paired_speedup": median(ratios), "candidate_wins": sum(r > 1 for r in ratios)}
        if name.startswith("newline_count_"):
            control = name.replace("_count_", "_")
            rows[name]["materialized_control"] = control
            rows[name]["materialized_over_count"] = {
                side: median(a / b for a, b in zip(samples[f"{side}/{control}"], samples[f"{side}/{name}"], strict=True))
                for side in SIDES}
    return rows


def measure(libraries, smoke):
    checks, functions = {}, {}
    for side in SIDES:
        exports = scan.slice_exports(libraries[side], scan.RECORD_EXPORTS, ctypes.c_uint64)
        checks[side] = scan.check_records(exports)
        functions.update({f"{side}/{name}": fn for name, fn in exports.items()})

    buffers = scan.BUFFERS[:1] if smoke else scan.BUFFERS
    offsets = (0, 1) if smoke else scan.OFFSETS
    orders = {kind: paired_orders(names, 4 if smoke else 12) for kind, names in scan.RECORD_GROUPS.items()}
    cases = []
    for address, data, answers in scan.record_inputs(buffers, offsets):
        size = len(data)
        for kind, names in scan.RECORD_GROUPS.items():
            samples = scan.buffer_samples(functions, orders[kind][0], address, size, answers[kind], orders[kind])
            if ctypes.string_at(address, size) != data:
                raise ValueError(f"{kind} modified its input")
            cases.append({"kind": kind, "bytes": size, "address_mod_64": address % 64,
                          "input_sha256": hashlib.sha256(data).hexdigest(), "verified_result": answers[kind],
                          "rows": paired_rows(names, size, samples)})
    return {"format": "crank.simd-scan.pairs.v1", "smoke": smoke, "preflight_cases": checks,
            "orders": orders, "cases": cases}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(root, revision, folder, kernel_sha256):
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=15).strip()
    if actual != revision:
        raise ValueError(f"expected revision {revision}, found {actual}")
    if digest(scan.SOURCE) != kernel_sha256:
        raise ValueError("scan kernel changed before build")
    subprocess.run([sys.executable, root / "crank", "build", scan.SOURCE, *FLAGS, "-o", folder],
                   cwd=root, check=True, timeout=120)
    if digest(scan.SOURCE) != kernel_sha256:
        raise ValueError("scan kernel changed during build")
    module = folder / "module.so"
    return {"revision": actual, "module_sha256": digest(module), "module_bytes": module.stat().st_size}


def collect(base, base_sha, output, smoke, *, mixed=False):
    runner = scan.tasks.runner()
    source = subprocess.check_output(["git", "show", "HEAD:" + scan.SOURCE.relative_to(scan.tasks.ROOT).as_posix()],
                                     cwd=scan.tasks.ROOT, timeout=15)
    kernel_sha256 = hashlib.sha256(source).hexdigest()
    with tempfile.TemporaryDirectory(prefix="simd-pairs-") as work:
        root = Path(work)
        builds = {"base": build(base, base_sha, root / "base", kernel_sha256),
                  "candidate": build(scan.tasks.ROOT, runner["revision"], root / "candidate", kernel_sha256)}
        modules = {side: root / side / "module.so" for side in SIDES}
        libraries = {side: ctypes.CDLL(str(module)) for side, module in modules.items()}
        report = measure(libraries, smoke)
        exports = scan.RECORD_EXPORTS
        if mixed:
            orders = paired_orders(simd_scan_mixed.MIXED_EXPORTS, 4 if smoke else 12)
            report["mixed"] = simd_scan_mixed.measure(libraries, smoke, orders)
            exports += simd_scan_mixed.MIXED_EXPORTS
        for side, module in modules.items():
            capture(module, output / side, builds[side]["module_sha256"], exports)
    report.update(runner=runner, kernel_sha256=kernel_sha256, flags=FLAGS, builds=builds,
                  clang=subprocess.check_output(["clang", "--version"], text=True, timeout=15).splitlines()[0])
    return report


def summary(report):
    host = report["runner"]
    base, candidate = (report["builds"][side]["revision"] for side in SIDES)
    lines = ["## Matched native record scans", "",
             f"{host['architecture']} · {host['cpu_model']} · base `{base}` · candidate `{candidate}`",
             "Each ratio compares the same export across revisions, including the scalar controls. "
             "A median base time divided by candidate time above one favors the candidate."]
    if report["smoke"]:
        lines += ["", "Smoke only. Use manual dispatch for throughput comparisons."]
    lines += ["", "| Export | Bytes | Offset | Base GiB/s | Candidate GiB/s | Paired speedup | Candidate wins |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for case in report["cases"]:
        passes = len(report["orders"][case["kind"]])
        for name, row in case["rows"].items():
            lines.append(f"| `{name}` | {case['bytes']:,} | {case['address_mod_64']} | {row['base_gib_per_s']:.3f} | "
                         f"{row['candidate_gib_per_s']:.3f} | {row['paired_speedup']:.3f}× | "
                         f"{row['candidate_wins']}/{passes} |")
    lines += ["", "### Counting versus materializing an equality mask", "",
              "Each ratio is the median materialized-mask time divided by direct-count time within one build.", "",
              "| Export | Bytes | Offset | Base | Candidate |",
              "| --- | ---: | ---: | ---: | ---: |"]
    for case in report["cases"]:
        for name, row in case["rows"].items():
            if "materialized_over_count" in row:
                ratios = row["materialized_over_count"]
                lines.append(f"| `{name}` | {case['bytes']:,} | {case['address_mod_64']} | "
                             f"{ratios['base']:.3f}× | {ratios['candidate']:.3f}× |")
    if "mixed" in report:
        lines.extend(simd_scan_mixed.summary(report["mixed"]))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=Path)
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--mixed", action="store_true", help="also measure mixed early-stop scans")
    args = parser.parse_args(argv)
    if not scan.tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    report = collect(args.base.resolve(), args.base_sha, args.output, args.smoke, mixed=args.mixed)
    (args.output / "pairs.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
