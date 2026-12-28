#!/usr/bin/env python3
"""Measure isolated saves through hosted native watch with a paired fresh arm."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import crank  # noqa: E402
from crank_lang.backends.c import backend  # noqa: E402
from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.tooling.build_watch import Rounds, captured  # noqa: E402
from tools.bench.benchmark_scalability import generate_workload  # noqa: E402

FORMAT = "crank.build-watch.v1"
ARTIFACTS = ("module.c", "module.h", "module.json", "module.layouts.json")
ARMS = ("fresh", "incremental")


@dataclass(frozen=True)
class Snapshot:
    c_bundle: dict
    artifacts: dict
    execution: tuple
    diagnostics: str


def check_parity(fresh, incremental, expected_stdout):
    for arm, found in zip(ARMS, (fresh, incremental), strict=True):
        if found.execution != (0, expected_stdout, b""):
            raise ValueError(f"{arm} executable gave {found.execution!r}, expected {expected_stdout!r}")
    for part in ("diagnostics", "c_bundle", "artifacts"):
        left, right = getattr(fresh, part), getattr(incremental, part)
        if left != right:
            if isinstance(left, dict):
                changed = sorted(name for name in left.keys() | right.keys() if left.get(name) != right.get(name))
                raise ValueError(f"{part} mismatch: {', '.join(changed)}")
            raise ValueError(f"{part} mismatch: {left!r} vs {right!r}")


class Arm:
    def __init__(self, entry, output, *, incremental):
        self.output = output
        self.executable = output / host_target().program_name
        words = ["build", "--watch", "--scalar", "-o", str(output), str(entry)]
        self.watch = Rounds(captured(crank.main, words), self.publish, incremental=incremental)
        self.incremental = incremental

    def publish(self, number, changed, watched, status, output, errors):
        if status:
            raise ValueError(f"watch round {number} failed: {errors}")
        if self.watch.used_incremental != self.incremental:
            raise ValueError(f"watch round {number} used the wrong compiler path")
        self.published = perf_counter_ns()
        self.process = subprocess.run([self.executable], capture_output=True, timeout=30)
        self.ran = perf_counter_ns()
        self.diagnostics = errors

    def sample(self, number, edit=None):
        build_artifacts = backend._build_artifacts
        emissions = []

        def at_c_boundary(emitter, source, manifest, *args, **kwargs):
            emitted = perf_counter_ns()
            bundle = {"source": source, "manifest": manifest, "header": emitter.native_header,
                      "entry": emitter.native_entry, **{f"unit {name}": unit
                                                       for name, unit in emitter.native_modules.items()}}
            emissions.append((emitted, bundle))
            return build_artifacts(emitter, source, manifest, *args, **kwargs)

        with patch.object(backend, "_build_artifacts", at_c_boundary):
            start = perf_counter_ns()
            changed = set()
            if edit is not None:
                file, text = edit
                file.write_text(text, encoding="utf-8")
                changed.add(str(file))
            self.watch.round(number, changed)
        if len(emissions) != 1:
            raise ValueError(f"watch round {number} reached native emission {len(emissions)} times")
        emitted, bundle = emissions[0]
        if not start <= emitted <= self.published <= self.ran:
            raise ValueError(f"watch round {number} reported milestones out of order")
        paths = {name: (self.output / name).read_bytes() for name in ARTIFACTS}
        snapshot = Snapshot(bundle, paths, (self.process.returncode, self.process.stdout, self.process.stderr),
                            self.diagnostics)
        receipt = json.loads((self.output / ".native-cache" / "build.json").read_text())
        stats = {"save_to_c_ms": (emitted - start) / 1e6,
                 "save_to_published_ms": (self.published - start) / 1e6,
                 "save_to_running_ms": (self.ran - start) / 1e6,
                 "objects": len(receipt["units"]),
                 "objects_reused": sum(unit["reused"] for unit in receipt["units"])}
        return snapshot, stats


def edit_source(original, amount):
    before = "    return total\n"
    if original.count(before) != 1:
        raise ValueError("the generated worker must have one return of total")
    return original.replace(before, f"    return total + {amount}\n")


def benchmark(folder, *, samples, lines, modules):
    work = generate_workload(folder, lines=lines, modules=modules)
    leaf = work.source.with_name("worker0.crk")
    original = leaf.read_text(encoding="utf-8")
    arms = {name: Arm(work.source, folder / name, incremental=(name == "incremental")) for name in ARMS}
    rows = []
    with patch.dict(os.environ, {"CRANK_NATIVE_OBJECT_CACHE": "", "UNI_NATIVE_JOBS": "1"}):
        seed = {name: arm.sample(1)[0] for name, arm in arms.items()}
        check_parity(*(seed[name] for name in ARMS), f"{work.expected}\n".encode())
        for amount in range(1, samples + 1):
            order = ARMS if amount % 2 else tuple(reversed(ARMS))
            edit = leaf, edit_source(original, amount)
            measured = {name: arms[name].sample(amount + 1, edit) for name in order}
            check_parity(*(measured[name][0] for name in ARMS), f"{work.expected + amount}\n".encode())
            rows.append({"edit": amount, "order": order, **{name: measured[name][1] for name in ARMS}})
    return {"format": FORMAT, "source_lines": work.lines, "worker_modules": modules,
            "samples": rows, "parity_comparisons": len(rows) + 1}


def compare_saves(base, candidate):
    """Report separate medians only for matching, parity-checked edit sequences."""
    def schedule(report):
        rows = report["samples"]
        if not rows or report["format"] != FORMAT or report["parity_comparisons"] != len(rows) + 1:
            raise ValueError("incomplete watch comparison")
        return report["source_lines"], report["worker_modules"], [(r["edit"], r["order"]) for r in rows]

    if schedule(base) != schedule(candidate):
        raise ValueError("watch workloads differ")
    return [(arm, *(median(row[arm]["save_to_running_ms"] for row in report["samples"])
                    for report in (base, candidate))) for arm in ARMS]


def positive(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=positive, default=3)
    parser.add_argument("--lines", type=positive, default=500)
    parser.add_argument("--modules", type=positive, default=5)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("incremental native watch requires Linux")
    with tempfile.TemporaryDirectory(prefix="crank-watch-benchmark-") as directory:
        report = benchmark(Path(directory), samples=args.samples, lines=args.lines, modules=args.modules)
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{report['source_lines']} lines, {report['worker_modules']} workers, "
          f"{report['parity_comparisons']} matching build pairs")
    for arm in ARMS:
        rows = [sample[arm] for sample in report["samples"]]
        for field in ("save_to_c_ms", "save_to_published_ms", "save_to_running_ms"):
            times = [row[field] for row in rows]
            print(f"{arm:>11} {field:>22} {median(times):8.2f} ms "
                  f"[{min(times):.2f}, {max(times):.2f}]")


if __name__ == "__main__":
    main()
