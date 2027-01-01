"""Measure checked service scan variants in the complete native log-summary CLI."""
import argparse
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

from crank_lang.tooling import benchmark_rss
from tools.bench import simd_scan_log as log, simd_scan_logs, simd_timing as timing

SOURCE = timing.tasks.ROOT / "benchmarks/simd-scan/service.crk"
CALLS = {
    "scalar": "scanner.scalar_end(line, from)",
    "simd128": "scanner.vector_end(16, line, from) catch fail Error.BadService",
    "simd256": "scanner.vector_end(32, line, from) catch fail Error.BadService",
    "grouped256": "scanner.grouped_end(line, from) catch fail Error.BadService",
    "logical64": "scanner.wide_end(line, from) catch fail Error.BadService",
}
ARMS = ("word", *CALLS)
TIMED = ("small", "cache", "streaming", *simd_scan_logs.MESSAGE_CASES, "boundaries")


def entry_for(source, arm):
    """Replace only the service name scan. Keep validation and error precedence."""
    if arm == "word":
        return source
    for old, new in ((b'import "core:bytes"', b'import "project:scanner"'),
                     (b"bytes.visible_ascii_end(line, from)", CALLS[arm].encode())):
        if source.count(old) != 1:
            raise ValueError(f"expected exactly one {old!r} in log-summary entry")
        source = source.replace(old, new)
    return source


def prepare(root):
    main = (log.APP / "main.crk").read_bytes()
    entry = (log.APP / "entry.crk").read_bytes()
    scanner = b"module applications.log_summary.scanner\n\n" + SOURCE.read_bytes()
    projects = {}
    for arm in ARMS:
        folder = root / arm / "applications/log_summary"
        folder.mkdir(parents=True)
        (folder / "main.crk").write_bytes(main)
        (folder / "entry.crk").write_bytes(entry_for(entry, arm))
        if arm != "word":
            (folder / "scanner.crk").write_bytes(scanner)
        projects[arm] = folder / "main.crk"
    return projects


def build(root, prepare_projects=prepare):
    paths, builds = {}, {}
    for arm, source in prepare_projects(root).items():
        output = root / arm / "out"
        subprocess.run([sys.executable, timing.tasks.ROOT / "crank", "build", source, *log.FLAGS, "-o", output],
                       cwd=root / arm, check=True, timeout=180)
        paths[arm] = output / "program"
        binary = paths[arm].read_bytes()
        sources = {p.relative_to(source.parent).as_posix(): log.programs.digest(p.read_bytes())
                   for p in sorted(source.parent.rglob("*"))
                   if p.suffix == ".crk" or p.name in ("crank.toml", "crank.lock")}
        builds[arm] = {"program_sha256": log.programs.digest(binary), "program_bytes": len(binary),
                       "sources": sources}
    return paths, builds


def capture(paths, builds, output):
    """Keep the linked loops alongside the measurements from the same binaries."""
    for arm, path in paths.items():
        if log.programs.digest(path.read_bytes()) != builds[arm]["program_sha256"]:
            raise ValueError(f"{arm}: executable changed during comparison")
        assembly = subprocess.check_output(
            ["objdump", "-d", "--no-show-raw-insn", "-j", ".text", path], timeout=30)
        (output / f"{arm}.asm").write_bytes(assembly)
        builds[arm]["assembly_sha256"] = log.programs.digest(assembly)


def wait_usage(child):
    """Wait for this child only. A cumulative child maximum would include the compiler."""
    fd = os.pidfd_open(child.pid)
    try:
        if not select.select([fd], [], [], 60)[0]:
            child.kill()
            raise TimeoutError("application exceeded 60 seconds")
        _, status, usage = os.wait4(child.pid, 0)
        child.returncode = os.waitstatus_to_exitcode(status)
        return usage
    finally:
        os.close(fd)


def execute(path, stdin, expected):
    with stdin.open("rb") as source:
        return run_program([path], expected, stdin.name, stdin=source)


def run_program(command, expected, case, *, status=0, cwd=None, stdin=subprocess.DEVNULL):
    # File-backed output avoids a full pipe blocking the child before wait4.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        start = time.perf_counter_ns()
        with subprocess.Popen(command, cwd=cwd, stdin=stdin, stdout=out, stderr=err) as child:
            usage = wait_usage(child)
            wall = time.perf_counter_ns() - start
        out.seek(0)
        err.seek(0)
        if child.returncode != status or err.read(1) or out.read(len(expected) + 1) != expected:
            raise ValueError(f"{command[0]}: unexpected exit, stderr or output for {case}")
    return {"wall_ns": wall, "cpu_ns": round((usage.ru_utime + usage.ru_stime) * 1e9)}


def peak_rss(path, stdin, expected):
    # A direct fork from this driver can inherit the Python memory high-water mark.
    result = benchmark_rss.run_with_peak_rss([path], input_path=stdin, timeout=60)
    if result.returncode or result.stderr or result.stdout != expected:
        raise ValueError(f"{path}: unexpected RSS probe exit, stderr or output for {stdin.name}")
    return result.peak_rss_kib


def measure(paths, root, smoke):
    executables = dict(paths, control_a=paths["word"], control_b=paths["word"])
    orders = timing.orders(tuple(executables), cycles=1 if smoke else 3)
    cases = simd_scan_logs.cases(smoke=smoke)
    inputs, results = {}, {}
    for name, (wire, expected) in cases.items():
        stdin = root / f"{name}.log"
        stdin.write_bytes(wire)
        coverage = simd_scan_logs.eligibility(wire)
        eligible, calls = coverage["eligible_64"], coverage["calls"]
        if ((name in ("small", "cache", "streaming", "short") and eligible)
                or (name == "mixed" and not 0 < eligible < calls)
                or (name == "extended" and (not calls or eligible / calls < 0.99))
                or (name == "boundaries" and not eligible == calls > 0)):
            raise ValueError(f"{name}: unexpected 64-byte scan coverage {coverage}")
        inputs[name] = {"bytes": len(wire), "eligibility": coverage, "input_sha256": log.programs.digest(wire),
                        "stdout_sha256": log.programs.digest(expected)}
        for path in paths.values():
            execute(path, stdin, expected)
    for name in TIMED:
        stdin = root / f"{name}.log"
        expected = cases[name][1]
        rows = {arm: [] for arm in executables}
        for order in orders:
            for arm in order:
                rows[arm].append(execute(executables[arm], stdin, expected))
        if log.programs.digest(stdin.read_bytes()) != inputs[name]["input_sha256"]:
            raise ValueError(f"{name}: input changed during comparison")
        metrics = {arm: {k: timing.stats(s[k] for s in samples) for k in samples[0]}
                   for arm, samples in rows.items()}

        def compare(base, candidate):
            return timing.paired(metrics[base]["wall_ns"]["samples"], metrics[candidate]["wall_ns"]["samples"])

        results[name] = {"metrics": metrics, "control": compare("control_a", "control_b"),
                         "vs_word": {arm: compare("word", arm) for arm in CALLS},
                         "logical64_vs": {arm: compare(arm, "logical64") for arm in ARMS if arm != "logical64"}}
    # Keep the native RSS supervisor outside every timed comparison.
    rss_orders = orders[:1 if smoke else 3]
    for name in TIMED:
        stdin = root / f"{name}.log"
        peaks = {arm: [] for arm in executables}
        for order in rss_orders:
            for arm in order:
                peaks[arm].append(peak_rss(executables[arm], stdin, cases[name][1]))
        for arm, values in peaks.items():
            results[name]["metrics"][arm]["peak_rss_kib"] = timing.stats(values)
        if log.programs.digest(stdin.read_bytes()) != inputs[name]["input_sha256"]:
            raise ValueError(f"{name}: input changed during RSS probes")
    return {"inputs": inputs, "orders": orders, "rss_orders": rss_orders, "cases": results, "smoke": smoke}


def summary(report):
    host = report["runner"]
    lines = ["## Native log-summary application", "",
             f"{host['architecture']} · {host['cpu_model']} · {host['revision']} · {len(report['orders'])} passes",
             "Each run includes startup, input, parsing, sorting and output. "
             "Above one favors the arm in Arm vs word and logical64 in logical64 vs arm. "
             "The controls repeat the same word executable. "
             f"Peak memory uses {len(report['rss_orders'])} separate native supervisor runs per arm.", "",
             f"Grouped and logical64 executable bytes identical: {report['identical_wide_binaries']}."]
    if report["smoke"]:
        lines += ["", "Smoke only. Repeat with the full streaming input before comparing timings."]
    for name, data in report["cases"].items():
        coverage = report["inputs"][name]["eligibility"]
        lines += ["", f"### {name} · {report['inputs'][name]['bytes']:,} input bytes",
                  f"64-byte block available for {coverage['eligible_64']:,} of {coverage['calls']:,} service scans. "
                  f"Longest suffix {coverage['max_remaining']:,} bytes.",
                  f"Same-executable paired ratio {data['control']['paired_speedup']:.3f}×.", "",
                  "| Arm | Binary bytes | Wall ms | P95 ms | CPU ms | Peak KiB | Arm vs word | logical64 vs arm | Wide wins |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for arm in ARMS:
            m = data["metrics"][arm]
            word = "—" if arm == "word" else f"{data['vs_word'][arm]['paired_speedup']:.3f}×"
            wide = data["logical64_vs"].get(arm)
            ratio = f"{wide['paired_speedup']:.3f}×" if wide else "—"
            wins = wide["wins"] if wide else "—"
            lines.append(f"| {arm} | {report['builds'][arm]['program_bytes']:,} | "
                         f"{m['wall_ns']['median']/1e6:.3f} | {m['wall_ns']['p95']/1e6:.3f} | "
                         f"{m['cpu_ns']['median']/1e6:.3f} | {m['peak_rss_kib']['median']:.0f} | "
                         f"{word} | {ratio} | {wins} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(argv)
    if not timing.tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    args.output.mkdir(parents=True, exist_ok=True)
    collector = benchmark_rss.prepare_collector()
    with tempfile.TemporaryDirectory(prefix="wide-log-") as work:
        paths, builds = build(Path(work))
        report = measure(paths, Path(work), args.smoke)
        capture(paths, builds, args.output)
        identical = paths["grouped256"].read_bytes() == paths["logical64"].read_bytes()
    report.update(format="crank.simd-scan.application.v1", builds=builds, flags=log.FLAGS,
                  runner=timing.runner(), rss_collector=collector, identical_wide_binaries=identical)
    (args.output / "log-summary.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as out:
        out.write(summary(report))


if __name__ == "__main__":
    main()
