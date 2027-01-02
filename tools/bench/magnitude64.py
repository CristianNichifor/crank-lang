"""Opt-in paired application trials, magnitude64 input. Shared-runner timings are descriptive."""
from array import array
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from scripts.bench_cachegrind import parse_cachegrind
from tools.bench import simd_timing as timing

ARMS = ("checked", "magnitude64")
SOURCE = """export extern "C" fn reduce_words(xs: []WORD, seed: WORD) -> WORD {
    mut total = seed
    for x in xs { total += x }
    return total
}
"""
FLAGS = ["-O3", "-fno-lto", "-pthread"]


def build(root, ty, arm):
    from crank_lang.backends.c.backend import CBackend, module_header
    from crank_lang.ir.pass_verify import verification
    from tools.checks.conformance import checked

    path = root / "sum.crk"
    path.write_text(SOURCE.replace("WORD", ty))
    experimental = arm == ARMS[1]
    with verification("native"):
        emitter = CBackend(checked(path), experimental_magnitude64=experimental)
        emitter.report_traps()
        source = emitter.generate()[0]
    if source.count("unsigned __int128 u_size_") != int(experimental):
        raise ValueError(f"{ty} {arm}: unexpected magnitude loop count")
    if experimental and "#if defined(__SIZEOF_INT128__) && !defined(__wasm__)" not in source:
        raise ValueError("missing native wide-integer guard")
    folder = root / arm
    folder.mkdir()
    code, exe = folder / "module.c", folder / "reduce"
    code.write_text(source)
    (folder / "module.h").write_text(module_header(emitter))
    flags = ["-DSIGNED_WORD"] if ty == "i64" else []
    subprocess.run(["clang", *FLAGS, *flags, "-I", folder, code, Path(__file__).with_suffix(".c"),
                    "-lm", "-o", exe], check=True, timeout=90)
    size = subprocess.check_output(["size", exe], text=True, timeout=10)
    return exe, {"binary_bytes": exe.stat().st_size, "text_bytes": int(size.splitlines()[1].split()[0]),
                 "source_bytes": code.stat().st_size}


def vectors(ty):
    high = (1 << (63 if ty == "i64" else 64)) - 1
    yield "empty", high, []
    yield "short", high - 15, [1] * 15
    yield "edge", high - 16, [1] * 16
    yield "late-overflow", high - 15, [1] * 16
    if ty == "i64":
        low = -1 << 63
        yield "minimum", 0, [low] + [0] * 15
        yield "minimum-seed", low, [1] * 16
        yield "safe-cancellation", 0, [high, -high] * 8
        yield "prefix-overflow", high, [1, -1] * 8
        yield "prefix-underflow", low, [-1, 1] * 8
    else:
        yield "maximum", 0, [high] + [0] * 15
        yield "maximum-spill", 0, [high, 1] + [0] * 14


def oracle(ty, seed, values):
    low, high = (-(1 << 63), 1 << 63) if ty == "i64" else (0, 1 << 64)
    total = seed
    for x in values:
        total += x
        if not low <= total < high:
            return None
    return total


def packet(ty, seed, values):
    return array("q" if ty == "i64" else "Q", [seed, *values]).tobytes()


def run(exe, data, rounds, expected, ty, wrapper=()):
    result = subprocess.run([*wrapper, exe, str(len(data) // 8 - 1), str(rounds)],
                            input=data, capture_output=True, timeout=90)
    if expected is None:
        message = result.stderr.decode()
        if (result.returncode >= 0 or result.stdout or not re.fullmatch(
                rf".*sum\.crk:3:\d+: error\[R002\]: Integer overflow for {ty}\n", message)):
            raise ValueError(f"unexpected overflow outcome: {result}")
        return result.returncode, message
    if result.returncode or result.stderr or not re.fullmatch(rb"-?\d+ \d+\n", result.stdout):
        raise ValueError(f"bad reduction output: {result}")
    value, elapsed = map(int, result.stdout.split())
    if value != expected:
        raise ValueError(f"expected {expected}, got {value}")
    return elapsed


def verify(exes, ty):
    checks = {}
    for case, seed, values in vectors(ty):
        data, expected = packet(ty, seed, values), oracle(ty, seed, values)
        results = [run(exes[a], data, 1, expected, ty) for a in ARMS]
        if expected is None and results[0] != results[1]:
            raise ValueError(f"{ty} {case}: different trap or diagnostic")
        checks[case] = expected if expected is not None else results[0]
    return checks


def measure(exes, ty, values, rounds):
    data = packet(ty, 7, values)
    expected = oracle(ty, 7, values)
    if expected is None:
        raise ValueError("timed reduction overflows")
    orders = timing.orders(ARMS)
    samples = {arm: [] for arm in ARMS}
    for order in orders:
        for arm in order:
            samples[arm].append(run(exes[arm], data, rounds, expected, ty))
    counts = {}
    for arm, exe in exes.items():
        path = exe.parent / "counts"
        run(exe, data, rounds, expected, ty,
            ["valgrind", "--tool=cachegrind", f"--cachegrind-out-file={path}",
             f"--log-file={exe.parent / 'valgrind.log'}"])
        counts[arm] = parse_cachegrind(path)["instructions"]
        if counts[arm] <= 0:
            raise ValueError("missing Cachegrind instruction count")
    return {"input_sha256": hashlib.sha256(data).hexdigest(), "expected": expected,
            "words": len(values), "rounds": rounds, "orders": orders,
            "process_Ir": counts, "elapsed_ns": {a: timing.stats(samples[a]) for a in ARMS},
            **timing.paired(*(samples[a] for a in ARMS))}


def main(output):
    output.mkdir(parents=True, exist_ok=True)
    report = {"runner": timing.runner(), "flags": FLAGS, "results": {}}
    lines = ["## Native checked vs experimental 64-bit reductions", "",
             "All pairs list checked first. Times exclude input and one warmup scan. "
             "Cachegrind Ir includes startup, input and warmup. Speedups are descriptive.", "",
             "| Type | Words × rounds | Median ms | Paired speedup | Process Ir | Text bytes |",
             "|---|---:|---:|---:|---:|---:|"]
    for ty in ("i64", "u64"):
        with TemporaryDirectory() as temp:
            built = {arm: build(Path(temp), ty, arm) for arm in ARMS}
            exes = {arm: result[0] for arm, result in built.items()}
            sizes = {arm: result[1] for arm, result in built.items()}
            cases = {}
            report["results"][ty] = {"checks": verify(exes, ty), "sizes": sizes, "cases": cases}
            for n in (16, 4096, 262144):
                values = [(i * 73 % 257) - (128 if ty == "i64" else 0) for i in range(n)]
                row = cases[n] = measure(exes, ty, values, 4194304 // n)
                times = " / ".join(f"{row['elapsed_ns'][a]['median'] / 1e6:.3f}" for a in ARMS)
                counts = " / ".join(str(row["process_Ir"][a]) for a in ARMS)
                text = " / ".join(str(sizes[a]["text_bytes"]) for a in ARMS)
                lines.append(f"| {ty} | {n} × {row['rounds']} | {times} | "
                             f"{row['paired_speedup']:.3f}× | {counts} | {text} |")
    (output / "magnitude64.json").write_text(json.dumps(report, indent=2) + "\n")
    (output / "summary.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
