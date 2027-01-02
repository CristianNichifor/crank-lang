"""Opt-in hosted trial of contiguous JSONL work, including preparation costs."""
import argparse
import json
from itertools import permutations
from pathlib import Path
from statistics import median
import subprocess
import tempfile
import time

from tools.bench import task_scaling as tasks


SOURCE = tasks.ROOT / "benchmarks/task-jsonl/main.crk"
POLICIES = {"serial": "s", "indexed": "i", "adaptive": "a", "cap-64": "l",
            "cap-128": "c", "cap-256": "h", "bytes": "b"}
CAPS = {"cap-64": 64, "cap-128": 128, "cap-256": 256}
LAYOUTS = ("uniform", "prefix", "spread")
CLUSTERS = ("prefix", "midpoint", "straddle", "suffix", "spread")
REPEATS = 42  # Each of seven policies follows each other policy seven times.
ROWS = 16_384
STRIDE = 64
WIDTHS = (128, 256, 512, 1024)
WIDTH_LAYOUTS = ("midpoint", "straddle", "spread")
SIZES = (1024, ROWS, 65_536)
CONTROLS = ("serial", "adaptive", "cap-128")
MODES = ("single_scan", "single_search", "repeat_scan", "repeat_search")


def records(layout, rows=ROWS, *, width=None):
    """Match the byte budget of the uniform control to every permutation of the skewed input."""
    if layout not in LAYOUTS and layout not in CLUSTERS:
        raise ValueError(layout)
    if rows < STRIDE or rows % STRIDE:
        raise ValueError("the record count must be a positive multiple of 64")
    heavy = rows // STRIDE
    if width is not None:
        if rows != ROWS or width not in WIDTHS or layout not in WIDTH_LAYOUTS:
            raise ValueError("unsupported fixed-budget cluster case")
        heavy = width
    # Distribute exactly the same excess message bytes across the long records.
    extra, remainder = divmod((rows // STRIDE) * (4096 - 16), heavy)
    if remainder or rows % heavy:
        raise ValueError("inexact JSONL record or byte budget")
    order = range(rows)
    if layout == "spread":
        spacing = rows // heavy
        order = (i // spacing if i % spacing == 0 else heavy + i - i // spacing - 1 for i in order)
    elif layout in ("midpoint", "straddle", "suffix"):
        # Row count is a multiple of 64. Keep IDs and messages together and
        # move the entire long block without permuting either block internally.
        start = {"midpoint": rows // 2, "straddle": (rows - heavy) // 2, "suffix": rows - heavy}[layout]
        order = [*range(heavy, heavy + start), *range(heavy), *range(heavy + start, rows)]

    def length(i):
        if layout == "uniform":
            # 4096 + 63 * 16 == 16 * (79 + 80 + 80 + 80).
            return 79 if i % 4 == 0 else 80
        return 16 + extra if i < heavy else 16

    return [json.dumps({"message": "x" * length(i), "id": 10000 + i},
                       separators=(",", ":")).encode() + b"\n" for i in order]


def partition_sizes(lines, policy):
    """Predict bytes per nonempty claim, counting line terminators."""
    sizes = [len(line) for line in lines]
    if policy == "serial":
        return [sum(sizes)]
    if policy == "bytes":
        target = -(-sum(sizes) // 16)
        parts, used = [], 0
        for size in sizes:
            used += size
            if used >= target:
                parts.append(used)
                used = 0
        if used: parts.append(used)
        return parts
    if policy not in ("adaptive", "indexed") and policy not in CAPS:
        raise ValueError(policy)
    grain = -(-len(lines) // 16)
    if policy in CAPS:
        grain = min(grain, CAPS[policy])
    return [sum(sizes[i:i + grain]) for i in range(0, len(lines), grain)]


def reference(lines):
    scores = [json.loads(line)["id"] * (len(line) - 1) for line in lines]
    return sum(scores), sum(i * score for i, score in enumerate(scores, 1)), len(scores)


def invoke(binary, selector, source, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("JSONL trial exceeded eight minutes")
    source.seek(0)
    start = time.perf_counter_ns()
    output = subprocess.run([binary, selector], stdin=source, cwd=tasks.ROOT, check=True,
                            timeout=min(remaining, 15), stdout=subprocess.PIPE).stdout
    wall = time.perf_counter_ns() - start
    return output, wall


def sample(binary, policy, source, deadline, expected, *, cancel=False, search=False):
    selector = POLICIES[policy]
    if search and policy != "serial":
        selector = selector.upper()
    output, wall = invoke(binary, selector + ("!" if cancel else ""), source, deadline)
    return {**batch_result(output, policy, expected, cancel), "wall_ns": wall}


def batch_result(output, policy, expected, cancel=False):
    actual, ordered, rows, groups, prep, run = map(int, output.split())
    if ((actual, ordered, rows, groups) != expected or prep < 0 or run < 0
            or (not cancel and run == 0) or (policy == "serial" and prep)
            or (not cancel and policy != "serial" and not prep)):
        raise ValueError(f"{policy} returned invalid JSONL result {output[:128]!r}")
    return {"prepare_ns": prep, "run_ns": run, "total_ns": prep + run}


def measured_orders():
    """Balance positions and ordered neighbors, including transitions between rounds."""
    policies = list(POLICIES)
    n = len(policies)
    # Seven is prime. Each nonzero stride visits every policy. Shifting the
    # start by twice that stride makes round boundaries advance by 3 * stride,
    # also a permutation of all nonzero strides.
    return [[policies[(2 * turn + slot) * stride % n] for slot in range(n)]
            for stride in range(1, n) for turn in range(n)]


def summarize_policies(results):
    for row in results.values():
        samples = row["samples"]
        row["median_ns"] = {key: median(s[key] for s in samples) for key in samples[0]}
        row["p95_total_ns"] = sorted(s["total_ns"] for s in samples)[(95 * REPEATS + 99) // 100 - 1]
        row["faster_than_adaptive"] = sum(s["total_ns"] < a["total_ns"]
                                          for s, a in zip(samples, results["adaptive"]["samples"], strict=True))
        for name, control in (("paired_speedup", "serial"), ("vs_indexed", "indexed"),
                              ("vs_adaptive", "adaptive"), ("vs_cap_128", "cap-128")):
            baseline = results[control]["samples"]
            row[name] = {key: median(a[key] / b[key] for a, b in zip(baseline, samples, strict=True))
                         for key in ("total_ns", "wall_ns")}


def compare_indexes(scan, search):
    for policy, row in search.items():
        pairs = list(zip(scan[policy]["samples"], row["samples"], strict=True))
        # Serial never constructs an index. Repeat it as a same-code noise control.
        keys = ["total_ns", "wall_ns"]
        if policy != "serial":
            keys.append("prepare_ns")
        row["vs_scan"] = {key: median(a[key] / b[key] for a, b in pairs) for key in keys}
        row["faster_than_scan"] = sum(b["total_ns"] < a["total_ns"] for a, b in pairs)


def verify_input(binary, lines, source, deadline):
    expected = reference(lines)
    data = {"records": len(lines), "bytes": sum(map(len, lines)), "verified_sum": expected[0],
            "verified_ordered_sum": expected[1]}
    verified, _ = invoke(binary, "v", source, deadline)
    if tuple(map(int, verified.split())) != (len(lines), data["bytes"]):
        raise ValueError(f"line index coverage mismatch {verified[:128]!r}")
    data["verified_offsets"] = len(lines) + 1
    return data, expected


def trial(binary, lines, source, deadline, *, smoke=False):
    data, expected = verify_input(binary, lines, source, deadline)
    arms = ("policies", "search_policies")
    for arm in arms:
        data[arm] = {p: {"claim_bytes": partition_sizes(lines, p), "participants": 1 if p in ("serial", "indexed") else 4,
                         "samples": []} for p in POLICIES}

    # Cancellation probes are correctness checks only. The first claim must
    # finish and no worker may acquire another after cancellation.
    for policy, entry in data["policies"].items():
        if policy == "serial":
            continue
        first = entry["claim_bytes"][0]
        used = 0
        prefix = []
        for line in lines:
            prefix.append(line)
            used += len(line)
            if used >= first:
                break
        if used != first or len(prefix) == len(lines):
            raise ValueError("a cancellation probe needs a nonempty unclaimed suffix")
        prefix_expected = reference(prefix)
        for arm in arms:
            sample(binary, policy, source, deadline, (*prefix_expected, 1), cancel=True, search=arm == "search_policies")
            data[arm][policy]["cancelled_after_rows"] = len(prefix)

    # Keep the original seven-policy order in each arm. Alternate which
    # block runs first so both arms lead 21 of the 42 measured rounds.
    orders = measured_orders()
    rounds = [orders[-1]] if smoke else [orders[-1], *orders]
    for turn, order in enumerate(rounds):
        for arm in (arms if turn % 2 == 0 else arms[::-1]):
            for policy in order:
                entry = data[arm][policy]
                measured = sample(binary, policy, source, deadline, (*expected, len(entry["claim_bytes"])),
                                  search=arm == "search_policies")
                if turn:
                    entry["samples"].append(measured)
    if not smoke:
        for arm in arms:
            summarize_policies(data[arm])
        compare_indexes(data["policies"], data["search_policies"])
    return data


def sustained_orders():
    """Cross all six policy orders with a balanced four-mode design."""
    for cycle in range(4):
        for turn, policies in enumerate(permutations(CONTROLS)):
            # Every mode occupies each slot and follows every other mode once per policy order.
            modes = [MODES[(turn + cycle + delta) % 4] for delta in (0, 1, 3, 2)]
            yield {"policies": list(policies), "modes": modes}


def process_sample(binary, source, deadline, policy, mode, expected, prefix=None):
    selector = POLICIES[policy]
    if mode.endswith("_search") and policy != "serial":
        selector = selector.upper()
    if prefix is not None:
        suffix, checks = "?", [prefix, expected]
    elif mode.startswith("repeat_"):
        suffix, checks = "8", [expected] * 8
    else:
        suffix, checks = "", [expected]
    output, wall = invoke(binary, selector + suffix, source, deadline)
    batches = [batch_result(line, policy, check, cancel=prefix is not None and i == 0)
               for i, (line, check) in enumerate(zip(output.splitlines(), checks, strict=True))]
    outside = wall - sum(b["total_ns"] for b in batches)
    if outside < 0:
        raise ValueError("JSONL batch times exceed process wall time")
    # Keep one statistical observation per process. The repeated observation
    # excludes the first batch from kernel medians but includes it in wall time.
    measured = batches[1:] or batches
    return {"batches": batches, "process_ns": wall, "outside_ns": outside,
            "wall_per_batch_ns": wall / len(batches), "first_total_ns": batches[0]["total_ns"],
            **{key: median(b[key] for b in measured) for key in ("prepare_ns", "run_ns", "total_ns")}}


def summarize_sustained(results):
    for mode, policies in results.items():
        for policy, row in policies.items():
            samples = row["samples"]
            med = {key: median(s[key] for s in samples) for key in samples[0] if key != "batches"}
            row["median_ns"] = med
            row["mad_total_ns"] = median(abs(s["total_ns"] - med["total_ns"]) for s in samples)
            row["p95_total_ns"] = sorted(s["total_ns"] for s in samples)[(95 * len(samples) + 99) // 100 - 1]
            for label, base in (("vs_serial", policies["serial"]), ("vs_adaptive", policies["adaptive"]),
                                ("vs_scan", results[mode.replace("search", "scan")][policy]),
                                ("vs_single", results[mode.replace("repeat", "single")][policy])):
                pairs = list(zip(base["samples"], samples, strict=True))
                keys = ["total_ns", "wall_per_batch_ns"]
                if policy != "serial" and label != "vs_serial":
                    keys.append("prepare_ns")
                row[label] = {key: median(a[key] / b[key] for a, b in pairs) for key in keys}
                row[label]["total_wins"] = sum(b["total_ns"] < a["total_ns"] for a, b in pairs)


def sustained_trial(binary, lines, source, deadline, *, smoke=False):
    data, expected = verify_input(binary, lines, source, deadline)
    counts = {p: len(partition_sizes(lines, p)) for p in CONTROLS}
    data["claim_counts"] = counts
    data["cancelled_after_rows"] = {}
    for policy in ("adaptive", "cap-128"):
        grain = min(-(-len(lines) // 16), CAPS.get(policy, len(lines)))
        prefix = (*reference(lines[:grain]), 1)
        for mode in ("repeat_scan", "repeat_search"):
            process_sample(binary, source, deadline, policy, mode, (*expected, counts[policy]), prefix)
        data["cancelled_after_rows"][policy] = grain

    results = {mode: {p: {"samples": []} for p in CONTROLS} for mode in MODES}
    orders = list(sustained_orders())
    for i, order in enumerate([orders[-1]] if smoke else [orders[-1], *orders]):
        for policy in order["policies"]:
            for mode in order["modes"]:
                measured = process_sample(binary, source, deadline, policy, mode, (*expected, counts[policy]))
                if i:
                    results[mode][policy]["samples"].append(measured)
    if not smoke:
        summarize_sustained(results)
        data["modes"] = results
    return data


def collect(*, smoke=False, sustained=False, clusters=False, widths=False):
    if sum((smoke, sustained, clusters, widths)) > 1:
        raise ValueError("choose a single JSONL trial")
    sustained = sustained or clusters or widths
    deadline = time.monotonic() + 480
    report = {"runner": tasks.runner(), "participants": 4, "warmups": 0 if smoke else 1,
              "repeats": 0 if smoke else REPEATS, "layouts": {}, "smoke": smoke}
    if sustained:
        report["measured_orders"] = list(sustained_orders())
        report["repeats"] = len(report["measured_orders"])
    elif not smoke:
        report["measured_orders"] = measured_orders()
        report["first_index_by_round"] = ["search", "scan"] * (REPEATS // 2)
    with tempfile.TemporaryDirectory(prefix="task-jsonl-") as directory:
        folder = Path(directory)
        effects = json.loads(tasks.invoke([*tasks.CRANK, "effects", SOURCE], deadline, 30))
        drains = [r for r in effects["tasks"] if r["function"] == "run"]
        if len(drains) != 4 or any(r["runs"] != "pool" for r in drains):
            raise ValueError("expected four pool-eligible JSONL drain sites")
        report["build_flags"] = ["--target", "native", "--threads", "4", "--release"]
        tasks.invoke([*tasks.CRANK, "build", SOURCE, *report["build_flags"], "-o", folder / "native"], deadline, 90)
        if sustained or smoke:
            report["sizes"] = {}
        sizes = SIZES if sustained or smoke else (ROWS,)
        if clusters:
            report["trial"] = "cluster-position"
            sizes = tuple(size for size in sizes if size >= ROWS)
        if widths:
            report["trial"] = "cluster-width"
            sizes = (ROWS,)
            byte_budget = sum(map(len, records("uniform")))
        for rows in sizes:
            layouts = CLUSTERS if clusters else LAYOUTS
            cases = ([(layout, width) for width in WIDTHS for layout in WIDTH_LAYOUTS]
                     if widths else [(layout, None) for layout in layouts])
            for layout, width in cases:
                lines = records(layout, rows, width=width)
                if widths and (len(lines) != rows or sum(map(len, lines)) != byte_budget):
                    raise ValueError("cluster trial changed the row or byte budget")
                path = folder / "input.jsonl"
                path.write_bytes(b"".join(lines))
                with path.open("rb") as source:
                    binary = folder / "native/program"
                    if rows == ROWS and not sustained:
                        report["layouts"][layout] = trial(binary, lines, source, deadline, smoke=smoke)
                    if sustained or smoke:
                        result = sustained_trial(binary, lines, source, deadline, smoke=smoke)
                        if clusters or widths:
                            result["claim_bytes"] = {p: partition_sizes(lines, p) for p in CONTROLS}
                        if widths:
                            result["long_rows"] = width
                            result["layout"] = layout
                        key = f"{layout}-{width}" if widths else layout
                        report["sizes"].setdefault(str(rows), {})[key] = result
    return report


def sustained_summary(report):
    host = report["runner"]
    lines = ["## JSONL process lifetime comparison", "",
             f"{host['architecture']} · {host['available_cpus']} available CPUs · {report['repeats']} paired rounds",
             "Single is a fresh process. Warm is the per-process median of batches 2–8, including preparation. "
             "Wall per batch divides whole-process time by eight. Ratios above one favor checked search. "
             "Serial repeats the same code in both blocks.", "",
             "| Rows | Layout | Policy | Single ms | First ms | Warm prep ms | Warm ms | Warm p95 ms | "
             "Wall/batch ms | Single vs scan | Warm vs scan | Warm vs serial | Warm vs adaptive | Wall/batch vs single |",
             "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for rows, cases in report["sizes"].items():
        for layout, data in cases.items():
            for policy, repeated in data["modes"]["repeat_search"].items():
                single = data["modes"]["single_search"][policy]
                ms = repeated["median_ns"]
                lines.append(f"| {rows} | {layout} | {policy} | {single['median_ns']['total_ns']/1e6:.3f} | "
                             f"{ms['first_total_ns']/1e6:.3f} | {ms['prepare_ns']/1e6:.3f} | {ms['total_ns']/1e6:.3f} | "
                             f"{repeated['p95_total_ns']/1e6:.3f} | {ms['wall_per_batch_ns']/1e6:.3f} | "
                             f"{single['vs_scan']['total_ns']:.3f}× | {repeated['vs_scan']['total_ns']:.3f}× | "
                             f"{repeated['vs_serial']['total_ns']:.3f}× | {repeated['vs_adaptive']['total_ns']:.3f}× | "
                             f"{repeated['vs_single']['wall_per_batch_ns']:.3f}× |")
    return "\n".join(lines) + "\n"


def cluster_summary(report):
    host = report["runner"]
    widths = report["trial"] == "cluster-width"
    subject = "width and position" if widths else "position"
    lines = [f"## JSONL cluster {subject} with checked LF search", "",
             f"{host['architecture']} · {host['available_cpus']} available CPUs · {report['repeats']} paired rounds",
             "Values compare cap 128 against adaptive unless marked vs serial. Above 1 favors cap 128. "
             "Warm totals include preparation. Wall/batch includes the first batch. "
             "Serial compares identical work across index modes as a noise control.", "",
             "| Rows | Layout | Max claim bytes adaptive/cap | Single | Warm | Warm wins | Warm p95 ms adaptive/cap | "
             "Single wall | Wall/batch | Single wall vs serial | Wall/batch vs serial | Serial warm control |",
             "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    if widths:
        lines[2:2] = ["Layout suffix counts long records. All cases have the same total byte budget.", ""]
    for rows, cases in report["sizes"].items():
        for layout, data in cases.items():
            fresh = data["modes"]["single_search"]["cap-128"]
            single = fresh["vs_adaptive"]
            repeated = data["modes"]["repeat_search"]
            warm = repeated["cap-128"]["vs_adaptive"]
            order = ("adaptive", "cap-128")
            claims = "/".join(str(max(data["claim_bytes"][key])) for key in order)
            tail = "/".join(f"{repeated[key]['p95_total_ns']/1e6:.3f}" for key in order)
            lines.append(f"| {rows} | {layout} | {claims} | {single['total_ns']:.3f}× | "
                         f"{warm['total_ns']:.3f}× | {warm['total_wins']} | {tail} | "
                         f"{single['wall_per_batch_ns']:.3f}× | {warm['wall_per_batch_ns']:.3f}× | "
                         f"{fresh['vs_serial']['wall_per_batch_ns']:.3f}× | "
                         f"{repeated['cap-128']['vs_serial']['wall_per_batch_ns']:.3f}× | "
                         f"{repeated['serial']['vs_scan']['total_ns']:.3f}× |")
    return "\n".join(lines) + "\n"


def summary(report):
    host = report["runner"]
    if report.get("smoke"):
        return (f"## JSONL native correctness ({host['architecture']})\n\n"
                f"Verified every line offset, both indexing paths, all seven policies and six cancellation "
                f"probes per path on each of three {ROWS:,}-record layouts. Also checked repeated batches "
                "and recovery after cancellation at all three sizes. No timing samples retained.\n")
    if report.get("trial") in ("cluster-position", "cluster-width"):
        return cluster_summary(report)
    if "sizes" in report:
        return sustained_summary(report)
    lines = ["## JSONL partition comparison with the byte loop", "",
             f"{host['architecture']} · {host['available_cpus']} available CPUs · up to four participants",
             "Total includes row indexing, partitioning and execution. Wall includes process startup and stdin. "
             "Speedups divide control by policy time in each paired round before taking the median. "
             "All indexed policies passed a separate cancellation probe after one claim.", "",
             "| Layout | Policy | Claims | Largest bytes | Prep ms | Run ms | Total ms | P95 ms | "
             "vs serial | Wall vs serial | vs indexed | vs cap 128 | vs adaptive | Wins vs adaptive |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for layout, data in report["layouts"].items():
        for policy, row in data["policies"].items():
            ms = row["median_ns"]
            parts, ratios = row["claim_bytes"], row["paired_speedup"]
            lines.append(f"| {layout} | {policy} | {len(parts)} | {max(parts):,} | "
                         f"{ms['prepare_ns']/1e6:.3f} | {ms['run_ns']/1e6:.3f} | {ms['total_ns']/1e6:.3f} | "
                         f"{row['p95_total_ns']/1e6:.3f} | {ratios['total_ns']:.2f}× | {ratios['wall_ns']:.2f}× | "
                         f"{row['vs_indexed']['total_ns']:.2f}× | {row['vs_cap_128']['total_ns']:.2f}× | "
                         f"{row['vs_adaptive']['total_ns']:.2f}× | {row['faster_than_adaptive']}/{len(row['samples'])} |")
    lines.extend(["", "## Checked byte search against the byte loop", "",
                  "Each ratio divides byte-loop time by search time for the same policy and round. "
                  "Serial repeats the same code in both blocks to show noise. "
                  "Both indexes matched at every offset on every layout.", "",
                  "| Layout | Policy | Prep ms | Total ms | P95 ms | Prep ratio | Total ratio | Wall ratio | "
                  "Total wins | vs serial | Wall vs serial |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for layout, data in report["layouts"].items():
        for policy, row in data["search_policies"].items():
            ms, ratios, serial = row["median_ns"], row["vs_scan"], row["paired_speedup"]
            prep = "—" if policy == "serial" else f"{ratios['prepare_ns']:.3f}×"
            lines.append(f"| {layout} | {policy} | {ms['prepare_ns']/1e6:.3f} | {ms['total_ns']/1e6:.3f} | "
                         f"{row['p95_total_ns']/1e6:.3f} | {prep} | {ratios['total_ns']:.3f}× | "
                         f"{ratios['wall_ns']:.3f}× | {row['faster_than_scan']}/{len(row['samples'])} | "
                         f"{serial['total_ns']:.3f}× | {serial['wall_ns']:.3f}× |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--sustained", action="store_true", help="compare fresh and repeated batches at three sizes")
    modes.add_argument("--clusters", action="store_true", help="move a heavy cluster across adaptive claim boundaries")
    modes.add_argument("--widths", action="store_true", help="vary long record count and placement at a fixed byte budget")
    modes.add_argument("--smoke", action="store_true", help="verify full-size inputs once without timing comparisons")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    args = parser.parse_args(argv)
    if not tasks.hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    report = collect(smoke=args.smoke, sustained=args.sustained, clusters=args.clusters, widths=args.widths)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(summary(report))


if __name__ == "__main__":
    main()
