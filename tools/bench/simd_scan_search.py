"""Compare newline counters in the complete native search application on hosted Linux."""
import argparse
import json
from pathlib import Path
import tempfile

from crank_lang.tooling import benchmark_rss
from tools.bench import simd_scan_app as app, simd_scan_search_inputs as inputs
from tools.bench import simd_scan_search_source as sources, simd_timing as timing
from tools.bench.benchmark_programs import digest


ARGS = ("needle", "corpus.txt")
MASKS = {"simd128": "mask128", "simd256": "mask256",
         "grouped256": "mask_grouped256", "logical64": "mask_logical64"}


def describe(name, data, expected, coverage):
    calls = coverage["calls"]
    eligible = coverage["eligible_64"]
    counted = coverage["bytes_counted"]
    if (calls != expected.count(b"\n") or not 0 <= eligible <= calls
            or not 64 * eligible <= counted <= len(data)
            or (name in ("short", "dense") and eligible)
            or (name in ("sparse", "streaming") and (not eligible or 2 * counted < len(data)))
            or (name == "mixed" and not 0 < eligible < calls)):
        raise ValueError(f"{name}: inconsistent newline-count coverage {coverage}")
    return {"bytes": len(data), "input_sha256": digest(data), "stdout_sha256": digest(expected),
            "stdout_bytes": len(expected), "status": 0 if expected else 1, "coverage": coverage}


def peak(path, folder, expected, status):
    run = benchmark_rss.run_with_peak_rss([path, *ARGS], cwd=folder, timeout=60)
    if run.returncode != status or run.stderr or run.stdout != expected:
        raise ValueError(f"{path}: unexpected RSS probe exit, stderr or output for {folder.name}")
    return run.peak_rss_kib


def comparisons(metrics):
    def pair(first, second):
        return timing.paired(metrics[first]["wall_ns"]["samples"], metrics[second]["wall_ns"]["samples"])

    return {"control": pair("control_a", "control_b"),
            "vs_scalar": {arm: pair("scalar", arm) for arm in sources.ARMS},
            "logical64_vs": {arm: pair(arm, "logical64") for arm in sources.ARMS if arm != "logical64"},
            "grouped_vs": {arm: pair(arm, "grouped256") for arm in sources.ARMS if arm != "grouped256"},
            "direct_vs_mask": {direct: pair(mask, direct) for direct, mask in MASKS.items()}}


def measure(paths, root, smoke):
    executables = dict(paths, control_a=paths["scalar"], control_b=paths["scalar"])
    orders = timing.orders(tuple(executables), cycles=1 if smoke else 2)
    rss_orders = orders[:1 if smoke else 3]
    corpus = inputs.cases(smoke=smoke)
    descriptions, results = {}, {}

    def run(name, path):
        return app.run_program([path, *ARGS], corpus[name][1], name,
                               cwd=root / name, status=descriptions[name]["status"])

    def check_file(name):
        if digest((root / name / ARGS[1]).read_bytes()) != descriptions[name]["input_sha256"]:
            raise ValueError(f"{name}: search input changed")

    # Use the same relative path for every executable so the rendered path is observable.
    for name, (wire, expected, coverage) in corpus.items():
        descriptions[name] = describe(name, wire, expected, coverage)
        (root / name).mkdir()
        (root / name / ARGS[1]).write_bytes(wire)
        for path in paths.values():
            run(name, path)
        check_file(name)
    for name in inputs.TIMED:
        samples = {arm: [] for arm in executables}
        for order in orders:
            for arm in order:
                samples[arm].append(run(name, executables[arm]))
        check_file(name)
        metrics = {arm: {key: timing.stats(row[key] for row in rows) for key in ("wall_ns", "cpu_ns")}
                   for arm, rows in samples.items()}
        results[name] = {"metrics": metrics, **comparisons(metrics)}

    # Fork the memory samples from the native supervisor after all time samples.
    for name in inputs.TIMED:
        peaks = {arm: [] for arm in executables}
        for order in rss_orders:
            for arm in order:
                peaks[arm].append(peak(executables[arm], root / name, corpus[name][1], descriptions[name]["status"]))
        check_file(name)
        for arm, values in peaks.items():
            results[name]["metrics"][arm]["peak_rss_kib"] = timing.stats(values)
    return {"inputs": descriptions, "orders": orders, "rss_orders": rss_orders, "cases": results, "smoke": smoke}


def summary(report):
    host = report["runner"]
    lines = ["## Native search with bulk newline counts", "",
             f"{host['architecture']} · {host['cpu_model']} · {host['revision']} · {len(report['orders'])} passes",
             "Wall time includes launch, file I/O, search and full output. Ratios divide same-pass times "
             "before taking the median. Both controls repeat the unchanged scalar executable."]
    if report["smoke"]:
        lines += ["", "Smoke only. Repeat with full inputs before comparing results."]
    for name, case in report["cases"].items():
        source = report["inputs"][name]
        coverage = source["coverage"]
        lines += ["", f"### {name} · {source['bytes']:,} input bytes",
                  f"{coverage['bytes_counted']:,} bytes counted across {coverage['calls']:,} gaps. "
                  f"{coverage['eligible_64']:,} fit a 64-byte block. "
                  f"Same-binary ratio {case['control']['paired_speedup']:.3f}×.", "",
                  "| Arm | Binary bytes | Wall ms | P95 ms | CPU ms | Peak KiB | Scalar/arm | Arm/grouped | Arm/wide |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for arm in sources.ARMS:
            m = case["metrics"][arm]
            grouped, wide = (f"{case[key][arm]['paired_speedup']:.3f}×" if arm in case[key] else "—"
                             for key in ("grouped_vs", "logical64_vs"))
            lines.append(f"| {arm} | {report['builds'][arm]['program_bytes']:,} | "
                         f"{m['wall_ns']['median']/1e6:.3f} | {m['wall_ns']['p95']/1e6:.3f} | "
                         f"{m['cpu_ns']['median']/1e6:.3f} | {m['peak_rss_kib']['median']:.0f} | "
                         f"{case['vs_scalar'][arm]['paired_speedup']:.3f}× | {grouped} | {wide} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(argv)
    if not timing.tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    args.output.mkdir(parents=True, exist_ok=True)
    collector = benchmark_rss.prepare_collector()
    with tempfile.TemporaryDirectory(prefix="search-count-") as work:
        root = Path(work).resolve()
        paths, builds = app.build(root, sources.prepare)
        report = measure(paths, root, args.smoke)
        app.capture(paths, builds, args.output)
    report.update(format="crank.simd-scan.search.v1", builds=builds, flags=app.log.FLAGS,
                  runner=timing.runner(), rss_collector=collector, arguments=ARGS)
    (args.output / "search.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
