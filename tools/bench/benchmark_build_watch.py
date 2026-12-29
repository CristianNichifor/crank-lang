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
from crank_lang.backends.c import backend, build_facts  # noqa: E402
from crank_lang.backends.c.native_build import digest_file, host_target  # noqa: E402
from crank_lang.tooling.build_watch import Rounds, captured  # noqa: E402
from tools.bench.benchmark_scalability import generate_workload, mutate  # noqa: E402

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
    def __init__(self, entry, output, *, incremental, facts=False, check_items=False):
        self.output = output
        self.executable = output / host_target().program_name
        words = ["build", "--watch", "--scalar", "-o", str(output), str(entry)]
        if facts:
            words.append("--build-facts")
        if check_items:
            words.append("--check-items")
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

    def reject(self, number, changed, *, item_line=None):
        """A failed save must diagnose the edit without touching the publication."""
        before = published_digests(self.output)
        replies = []
        with patch.object(self.watch, "publish", lambda *args: replies.append(args)):
            self.watch.round(number, {str(changed)})
        [(_, _, _, status, output, errors)] = replies
        if item_line is not None:
            # Documentation is checked after lowering, so the module arm
            # must reach E821 without falling back to the fresh compiler.
            if (status != 1 or f"{changed.resolve()}:{item_line}:9: error[E821]" not in errors
                    or self.watch.used_incremental != self.incremental):
                raise ValueError(f"expected a checked documentation diagnostic, got {status}: {errors}")
        elif status != 1 or "E108" not in errors or self.watch.used_incremental:
            raise ValueError(f"expected a fresh argument-count diagnostic, got {status}: {errors}")
        if published_digests(self.output) != before:
            raise ValueError("failed save changed the published artifacts or native object receipt")
        process = subprocess.run([self.executable], capture_output=True, timeout=30)
        if (process.returncode, process.stdout, process.stderr) != (0, self.process.stdout, b""):
            raise ValueError("failed save lost the runnable program")
        return status, output, errors

    def sample(self, number, edit=None, *, saved=()):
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
            changed = {str(path) for path in saved}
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


def published_digests(output):
    """Include sidecars and both receipts, excluding private object files."""
    names = [path.name for path in output.iterdir() if path.is_file()]
    names.append(".native-cache/build.json")
    return {name: digest_file(output / name) for name in names}


def checked_facts(output, source, runtime):
    """Bind the receipt to the generated project, observed runtime reads and real outputs."""
    names = (*ARTIFACTS, "module.ir.json", host_target().program_name, "build.json")
    _, facts = build_facts._read_reproduction(output / name for name in names)
    inputs = {path.name: digest_file(path) for path in source.glob("*.crk")}
    inputs.update(("runtime:" + Path(path).name, digest_file(path)) for path in runtime)
    if "runtime:c_runtime.h" not in inputs or inputs != facts["inputs"]:
        changed = sorted(name for name in inputs.keys() | facts["inputs"].keys()
                         if inputs.get(name) != facts["inputs"].get(name))
        raise ValueError(f"build facts do not describe the current sources and runtime: {changed}")
    return facts


def verify_recovery(folder, work):
    """Separate from the timed workload. A caller temporarily sees an incompatible dependency."""
    entry = work.source
    leaf = entry.with_name("worker0.crk")
    original = {path: path.read_bytes() for path in (entry, leaf)}
    arms = {name: Arm(entry, folder / "recovery" / name, incremental=(name == "incremental"), facts=True, check_items=True)
            for name in ARMS}
    evidence = {}

    def pair(number, stage, expected, saved=()):
        results = {name: arm.sample(number, saved=saved) for name, arm in arms.items()}
        check_parity(*(results[name][0] for name in ARMS), f"{expected}\n".encode())
        facts = {name: checked_facts(arm.output, entry.parent, arm.watch.files.runtime)
                 for name, arm in arms.items()}
        # Binary debug paths and IR analysis counters may differ. Their digests
        # must match each arm's own files. Compare the portable inputs directly.
        for field in ("inputs", "compiler_sha256", "target", "clang", "native_artifact", "optimize"):
            if facts["fresh"][field] != facts["incremental"][field]:
                raise ValueError(f"{stage} build facts differ in {field}")
        evidence[stage] = {
            "inputs": facts["fresh"]["inputs"],
            "outputs": {name: facts[name]["outputs"] for name in ARMS},
            "objects_reused": {name: results[name][1]["objects_reused"] for name in ARMS},
        }

    pair(1, "initial", work.expected)
    mutate(folder, "public-interface")
    repair = entry.read_bytes()
    entry.write_bytes(original[entry])
    rejected = [arm.reject(2, leaf) for arm in arms.values()]
    if rejected[0] != rejected[1]:
        raise ValueError("watch diagnostics or status differ for the stale caller")
    evidence["rejected"] = {"status": rejected[0][0], "diagnostic": "E108", "publication_preserved": True}
    entry.write_bytes(repair)
    pair(3, "repaired", work.expected + 7, (entry,))
    # A documentation-only error in an imported file must be visible
    # even when the caller can reuse its previous check.
    worker = leaf.read_bytes()
    declaration = b"export fn score_0("
    if worker.count(declaration) != 1:
        raise ValueError("expected one worker declaration")
    broken = worker.replace(declaration, b"/// See [Missing].\n" + declaration)
    leaf.write_bytes(broken)
    line = worker[:worker.index(declaration)].count(b"\n") + 1
    rejected = [arm.reject(4, leaf, item_line=line) for arm in arms.values()]
    if rejected[0] != rejected[1]:
        raise ValueError("watch diagnostics or status differ for the broken documentation link")
    evidence["item_rejected"] = {"status": rejected[0][0], "diagnostic": "E821", "publication_preserved": True}
    # Same size and timestamp, as on a filesystem with coarse timestamps.
    stamp = leaf.stat()
    leaf.write_bytes(broken.replace(b"[Missing]", b"[score_0]"))
    os.utime(leaf, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    pair(5, "item_repaired", work.expected + 7, (leaf,))
    for path, data in original.items():
        path.write_bytes(data)
    pair(6, "reverted", work.expected, original)
    if evidence["initial"]["inputs"] != evidence["reverted"]["inputs"]:
        raise ValueError("reverted source and runtime receipts differ from the original")
    for name in ARMS:
        first = evidence["initial"]["outputs"][name]
        last = evidence["reverted"]["outputs"][name]
        if any(first[part] != last[part] for part in ARTIFACTS):
            raise ValueError(f"{name} reverted C, manifest, header or layouts differ from the original")
    return evidence


def edit_source(original, amount):
    before = "    return total\n"
    if original.count(before) != 1:
        raise ValueError("the generated worker must have one return of total")
    return original.replace(before, f"    return total + {amount}\n")


def benchmark(folder, *, samples, lines, modules, recovery=False):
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
        report = {"format": FORMAT, "source_lines": work.lines, "worker_modules": modules,
                  "samples": rows, "parity_comparisons": len(rows) + 1}
        if recovery:
            leaf.write_text(original, encoding="utf-8")
            report["recovery"] = verify_recovery(folder, work)
    return report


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
    parser.add_argument("--verify-recovery", action="store_true",
                        help="also check native receipts and recovery after an interface edit outside timing")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("incremental native watch requires Linux")
    with tempfile.TemporaryDirectory(prefix="crank-watch-benchmark-") as directory:
        report = benchmark(Path(directory), samples=args.samples, lines=args.lines, modules=args.modules,
                           recovery=args.verify_recovery)
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{report['source_lines']} lines, {report['worker_modules']} workers, "
          f"{report['parity_comparisons']} matching build pairs")
    if args.verify_recovery:
        print("Untimed checks passed for build receipts, stale caller E108, repair, broken item link E821 and reversal")
    for arm in ARMS:
        rows = [sample[arm] for sample in report["samples"]]
        for field in ("save_to_c_ms", "save_to_published_ms", "save_to_running_ms"):
            times = [row[field] for row in rows]
            print(f"{arm:>11} {field:>22} {median(times):8.2f} ms "
                  f"[{min(times):.2f}, {max(times):.2f}]")


if __name__ == "__main__":
    main()
