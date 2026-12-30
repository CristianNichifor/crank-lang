"""Opt-in Direct Wasm instruction counts for checked visible-ASCII scans."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.profiling import wasm_instruction_profile as profiler


FUNCTIONS = ("scan_word", "scan_128", "scan_256", "scan_4x128")
# Prefix lengths 0, 33, 66, 32, 65, 31, 64 sum to 291. A full cycle
# permutes every length from 0 to 66, whose sum is 2211.
EXPECTED = {0: 0, 7: 291, 67: 2211, 134: 4422}


def main():
    binary, manifest, names, stack = profiler.direct_module(Path(__file__).with_name("main.crk"))
    counts = {}
    for function in FUNCTIONS:
        profiles = profiler.run(binary, manifest[function]["symbol"], tuple(EXPECTED),
                                stack_global=stack, names=names)
        for profile, (rounds, expected) in zip(profiles, EXPECTED.items(), strict=True):
            if profile["rounds"] != rounds or int(profile["value"]) != expected:
                raise ValueError(f"{function}({rounds}) expected {expected}, got {profile['value']}")
        rows = profiler.per_iteration(profiles[-2], profiles[-1])
        counts[function] = profiler.totals(rows)
        if counts[function]["total"] <= 0:
            raise ValueError(f"{function} produced no additional instructions for a second cycle")
    print("Direct Wasm instructions per scan, averaged over one extra 67-scan cycle")
    print("function      instructions   loads   calls   vs word")
    baseline = counts["scan_word"]["total"]
    for function, row in counts.items():
        print(f"{function:<12} {float(row['total']):>13.2f} {float(row['load']):>7.2f} "
              f"{float(row['call']):>7.2f} {float(row['total'] / baseline):>8.3f}")


if __name__ == "__main__":
    main()
