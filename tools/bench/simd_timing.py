"""Balanced same-host scan trials on GitHub-hosted Linux runners."""
import os
from pathlib import Path
from statistics import median
import subprocess

from tools.bench import task_scaling as tasks


def orders(names, cycles=4):
    """Balance positions and every ordered neighbour within each even-sized cycle."""
    n = len(names)
    if n < 2 or n % 2 or len(set(names)) != n or cycles < 1:
        raise ValueError("expected distinct labels in even groups and at least one cycle")
    # 0, +1, -1, +2, -2, ... gives every nonzero step modulo n once.
    offsets = [(i + 1) // 2 if i % 2 else -(i // 2) for i in range(n)]
    return [[names[(turn + offset) % n] for offset in offsets] for turn in range(n * cycles)]


def stats(samples):
    """Keep pass order in the raw data. Use nearest-rank p95."""
    values = list(samples)
    if not values or min(values) < 0:
        raise ValueError("expected nonnegative samples")
    rank = (95 * len(values) + 99) // 100
    return {"median": median(values), "p95": sorted(values)[rank - 1], "samples": values}


def paired(baseline, candidate):
    ratios = []
    for first, second in zip(baseline, candidate, strict=True):
        if first <= 0 or second <= 0:
            raise ValueError("expected positive paired times")
        ratios.append(first / second)
    return {"paired_speedup": median(ratios), "wins": sum(r > 1 for r in ratios)}


def cpu_features(cpuinfo):
    # Linux reports x86 flags or ARM Features. Keep their common subset.
    flags = []
    for line in cpuinfo.splitlines():
        key, _, value = line.partition(":")
        if key.strip() in ("flags", "Features"):
            flags.append(set(value.split()))
    return sorted(set.intersection(*flags)) if flags else []


def runner():
    return dict(tasks.runner(), run_id=os.environ.get("GITHUB_RUN_ID"),
                attempt=os.environ.get("GITHUB_RUN_ATTEMPT"),
                cpu_features=cpu_features(Path("/proc/cpuinfo").read_text()),
                clang=subprocess.check_output(["clang", "--version"], text=True, timeout=15).splitlines()[0])
