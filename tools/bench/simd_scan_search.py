"""Compare newline counters and substring filters in the complete native search application on hosted Linux."""
import argparse
import json
from pathlib import Path
import tempfile

from crank_lang.tooling import benchmark_rss
from tools.bench import simd_scan_app as app, simd_scan_search_inputs as inputs
from tools.bench import simd_scan_search_source as sources, simd_timing as timing
from tools.bench.benchmark_programs import digest


ARGS = ("needle", "corpus.txt")
DENSE_ARMS = ("scalar", "simd256", "grouped256", "control_a")
FILTER_ARMS = ("simd256", *sources.FILTERS, "repeat256")
BLOCK_ARMS = ("simd256", "grouped256", "logical64", "repeat256")
MASKS = {"simd128": "mask128", "simd256": "mask256",
         "grouped256": "mask_grouped256", "logical64": "mask_logical64"}


def verify_production(builds):
    """Prevent accidentally timing a generated scanner in place of the real application."""
    project = builds["simd256"]["sources"]
    for name in ("crank.toml", "main.crk", "options.crk", "matching/find.crk", "matching/wildcard.crk"):
        if project.get(name) != digest((sources.APP / name).read_bytes()):
            raise ValueError(f"simd256 differs from the production application at {name}")
    if "matching/scanner.crk" in project:
        raise ValueError("production application contains a trial-only scanner")
    if builds["scalar"]["sources"]["matching/find.crk"] == project["matching/find.crk"]:
        raise ValueError("expected the frozen scalar baseline and production source to differ")


def describe(name, data, expected, coverage):
    calls = coverage["calls"]
    direct, eligible = coverage["eligible_32"], coverage["eligible_64"]
    counted = coverage["bytes_counted"]
    if (calls != expected.count(b"\n") or not 0 <= eligible <= direct <= calls
            or not 32 * (direct + eligible) <= counted <= len(data)
            or (name in ("short", "dense") and direct)
            or (name in ("sparse", "streaming") and (not eligible or 2 * counted < len(data)))
            or (name == "mixed" and not 0 < eligible < direct < calls)):
        raise ValueError(f"{name}: inconsistent newline-count coverage {coverage}")
    if name == "dense_blocks":
        gaps = list(range(64, 96)) * (calls // 32)
        if (eligible != calls or len(gaps) != calls or not calls or sum(gaps) != counted
                or [len(gap) for gap in data.split(b"needle\n")] != gaps + [0]):
            raise ValueError(f"{name}: inconsistent block coverage {coverage}")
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


def block_tail(orders, metrics):
    reference = metrics["simd256"]["wall_ns"]
    comparisons = {}
    for arm, row in metrics.items():
        wall = row["wall_ns"]
        paired = timing.paired(reference["samples"], wall["samples"])
        penalties = timing.stats(value / base for base, value in
                                 zip(reference["samples"], wall["samples"], strict=True))
        comparisons[arm] = {**paired, "p95_over_production": wall["p95"] / reference["p95"],
                            "paired_ratio_p95": penalties["p95"]}
    return {"orders": orders, "metrics": metrics, "vs_production": comparisons}


def measure(paths, root, smoke):
    executables = dict(paths, control_a=paths["scalar"], control_b=paths["scalar"])
    counters = tuple(arm for arm in executables if arm not in sources.FILTERS)
    orders = timing.orders(counters, cycles=1 if smoke else 2)
    executables["repeat256"] = paths["simd256"]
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

    block_calls = 64 if smoke else 8192
    if descriptions["dense_blocks"]["coverage"]["calls"] != block_calls:
        raise ValueError(f"dense_blocks: expected {block_calls} eligible gaps")

    def timed(name, passes):
        samples = {arm: [] for arm in passes[0]}
        for order in passes:
            for arm in order:
                samples[arm].append(run(name, executables[arm]))
        check_file(name)
        return {arm: {key: timing.stats(row[key] for row in rows) for key in ("wall_ns", "cpu_ns")}
                for arm, rows in samples.items()}

    for name in inputs.TIMED:
        metrics = timed(name, orders)
        results[name] = {"metrics": metrics, **comparisons(metrics)}

    # Keep a larger tail sample separate from the original 24-pass comparison.
    dense_orders = timing.orders(DENSE_ARMS, cycles=1 if smoke else 30)
    dense = timed("dense", dense_orders)
    baseline = dense["scalar"]["wall_ns"]
    dense_tail = {"orders": dense_orders, "metrics": dense,
                  "vs_scalar": {arm: timing.paired(baseline["samples"], row["wall_ns"]["samples"])
                                for arm, row in dense.items()},
                  "p95_over_scalar": {arm: row["wall_ns"]["p95"] / baseline["p95"]
                                      for arm, row in dense.items()}}

    block_orders = timing.orders(BLOCK_ARMS, cycles=1 if smoke else 30)
    blocks = block_tail(block_orders, timed("dense_blocks", block_orders))

    # Change only the literal matcher. The original counter comparisons
    # keep their balanced 24 passes and their own scalar repeat controls.
    filters = {}
    for name in inputs.FILTER_TIMED:
        cycles = 30 if name in ("dense", "dense_blocks") else 6
        passes = timing.orders(FILTER_ARMS, cycles=1 if smoke else cycles)
        filters[name] = block_tail(passes, timed(name, passes))

    # Fork the memory samples from the native supervisor after all time samples.
    for name in inputs.TIMED:
        peaks = {arm: [] for arm in rss_orders[0]}
        for order in rss_orders:
            for arm in order:
                peaks[arm].append(peak(executables[arm], root / name, corpus[name][1], descriptions[name]["status"]))
        check_file(name)
        for arm, values in peaks.items():
            results[name]["metrics"][arm]["peak_rss_kib"] = timing.stats(values)
    return {"inputs": descriptions, "orders": orders, "rss_orders": rss_orders, "cases": results,
            "dense_tail": dense_tail, "block_tail": blocks, "filters": filters, "smoke": smoke}


def summary(report):
    host = report["runner"]
    lines = ["## Native search with bulk newline counts", "",
             f"{host['architecture']} · {host['cpu_model']} · {host['revision']} · {len(report['orders'])} passes",
             "Wall time includes launch, file I/O, search and full output. Ratios divide same-pass times "
             "before taking the median. simd256 is the production source. Both controls repeat the frozen scalar loop."]
    if report["smoke"]:
        lines += ["", "Smoke only. Repeat with full inputs before comparing results."]
    tail = report["dense_tail"]
    lines += ["", f"### Dense latency · {len(tail['orders'])} additional passes",
              "The p95 ratio divides the two p95 values. Above one means slower tail latency. "
              "control_a repeats scalar.", "",
              "| Arm | Median ms | P95 ms | P95 / scalar p95 | Paired scalar / arm |",
              "| --- | ---: | ---: | ---: | ---: |"]
    for arm in DENSE_ARMS:
        wall = tail["metrics"][arm]["wall_ns"]
        lines.append(f"| {arm} | {wall['median']/1e6:.3f} | {wall['p95']/1e6:.3f} | "
                     f"{tail['p95_over_scalar'][arm]:.3f}× | {tail['vs_scalar'][arm]['paired_speedup']:.3f}× |")
    blocks = report["block_tail"]
    calls = report["inputs"]["dense_blocks"]["coverage"]["calls"]
    lines += ["", f"### Dense 64-byte blocks · {len(blocks['orders'])} passes",
              f"{calls:,} gaps with equal scalar tails. repeat256 repeats production. "
              "Both tail ratios above one mean slower than production.", "",
              "| Arm | Median ms | P95 ms | P95 / production p95 | Paired p95 arm / production | "
              "Paired median production / arm | Wins |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for arm in BLOCK_ARMS:
        wall = blocks["metrics"][arm]["wall_ns"]
        pair = blocks["vs_production"][arm]
        lines.append(f"| {arm} | {wall['median']/1e6:.3f} | {wall['p95']/1e6:.3f} | "
                     f"{pair['p95_over_production']:.3f}× | {pair['paired_ratio_p95']:.3f}× | "
                     f"{pair['paired_speedup']:.3f}× | {pair['wins']} |")
    lines += ["", "### Literal search with the production newline counter",
              "The baseline tests eight positions per word. repeat256 repeats production. "
              "Both tail ratios above one mean slower than production.", "",
              "| Input | Arm | Passes | Median ms | P95 ms | P95 / production p95 | Paired p95 arm / production | "
              "Paired median production / arm | Wins |",
              "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name, case in report["filters"].items():
        for arm in FILTER_ARMS:
            wall = case["metrics"][arm]["wall_ns"]
            pair = case["vs_production"][arm]
            lines.append(f"| {name} | {arm} | {len(case['orders'])} | {wall['median']/1e6:.3f} | "
                         f"{wall['p95']/1e6:.3f} | {pair['p95_over_production']:.3f}× | "
                         f"{pair['paired_ratio_p95']:.3f}× | {pair['paired_speedup']:.3f}× | {pair['wins']} |")
    for name, case in report["cases"].items():
        source = report["inputs"][name]
        coverage = source["coverage"]
        lines += ["", f"### {name} · {source['bytes']:,} input bytes",
                  f"{coverage['bytes_counted']:,} bytes counted across {coverage['calls']:,} gaps. "
                  f"{coverage['eligible_32']:,} fit a 32-byte block and {coverage['eligible_64']:,} fit 64 bytes. "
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
        verify_production(builds)
        report = measure(paths, root, args.smoke)
        app.capture(paths, builds, args.output)
    report.update(format="crank.simd-scan.search.v2", builds=builds, flags=app.log.FLAGS,
                  production="simd256", baseline="scalar",
                  runner=timing.runner(), rss_collector=collector, arguments=ARGS)
    (args.output / "search.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
