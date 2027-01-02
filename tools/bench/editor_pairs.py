"""Interleave fresh stdio editor processes with an independent same-revision control.

    python tools/bench/editor_pairs.py --base ../base --samples 6 --output editor-pairs.json

Run in the candidate checkout. All three arms use a shared temporary copy
of its application sources and the same fresh whole-analysis oracle. Six
rounds cover every ordering once, with 18 new servers per project and mode. Opening
starts after initialization and ends at the imported file's diagnostics.
Inspect open plus edit plus navigation together for displaced latency.
The control range describes these observations only. Repeat a comparison
that overlaps this range before crediting an improvement.
"""
import argparse
from functools import partial
import json
from math import ceil, isclose, isfinite
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_lsp as bench

ARMS = ("base", "candidate", "control")
OPENINGS = (("first_entry_ms", "open_entry_ms"), ("first_import_ms", "open_import_ms"),
            ("first_reopen_ms", "reopen_ms"))
STAGES = (*OPENINGS[0], *OPENINGS[1], "open_ms", "edit_ms", "navigation_ms",
          "undo_edit_ms", "undo_navigation_ms", *OPENINGS[2], "reopen_navigation_ms")
TARGETS = {"open_ms": 500, "navigation_ms": 200, "undo_edit_ms": 75}


def orders(samples):
    """Balance positions every three rounds and predecessors every six."""
    if samples <= 0 or samples % 3:
        raise ValueError("use a positive multiple of three sessions")
    rotations = [ARMS[i:] + ARMS[:i] for i in range(3)]
    sequence = rotations + [order[::-1] for order in rotations]
    return [sequence[i % 6] for i in range(samples)]


def session(tree, inputs, preview=True, *, command=None, client=None):
    command = command or [sys.executable, str(tree / "crank"), "lsp"]
    factory = partial(client or bench.Client, cwd=tree, command=command)
    return bench.edit_before_navigation(*inputs, timeout=60, client_factory=factory,
                                        references_first=True, undo=True, opening_detail=True,
                                        request_preview=preview)


def oracle(root):
    """All processes see the very same paths, buffers and whole-analysis answers."""
    initialize, entry, imported, navigation = bench.project_inputs(root, *bench.PROJECTS[root.name])
    edited = imported["textDocument"]
    changed = bench.semantic_source(root.name, edited["text"])
    original = bench.fresh_answers(initialize, (entry, imported), navigation)
    expected = bench.fresh_answers(initialize, (entry, bench.open_document(edited["uri"], changed)), navigation)
    definitions, references = (original[1][method] for method in bench.NAVIGATION)
    if (original != bench.fresh_answers(initialize, (entry,), navigation)
            or original != expected or original[0] or not definitions or definitions[0]["uri"] != edited["uri"]
            or not references or definitions[0] not in references
            or not any(site["uri"] == entry["textDocument"]["uri"] for site in references)):
        raise AssertionError(f"{root.name}: semantic edit must preserve clean diagnostics and cross-file answers")
    return initialize, entry, imported, changed, navigation, expected


def summarize(rounds, *, ordinary=False):
    schedule = orders(len(rounds))
    previews = {}
    for order, group in zip(schedule, rounds, strict=True):
        if tuple(group) != order:
            raise ValueError("incomplete or out-of-order editor comparison")
        for arm, row in group.items():
            bench._cold_timings(arm, row, "paired", split=True, order=bench.NAVIGATION[::-1])
            preview = row.get("syntax_preview")
            if (type(preview) is not bool or previews.setdefault(arm, preview) != preview
                    or (preview if ordinary else arm != "base" and not preview)):
                raise ValueError(f"{arm}: missing or inconsistent syntax preview negotiation")
            if (any(type(row.get(key)) not in (int, float) or not isfinite(row[key]) or row[key] <= 0
                    for key in STAGES)
                    or any(row[first] > row[full] or (not preview and row[first] != row[full])
                           for first, full in OPENINGS)
                    or not isclose(row["open_entry_ms"] + row["open_import_ms"], row["open_ms"],
                                   rel_tol=0, abs_tol=.0010001)):
                raise ValueError(f"{arm}: inconsistent editor timing")

    def elapsed(row, key):
        if key == "through_first_navigation_ms":
            return row["open_ms"] + row["edit_ms"] + row["navigation_ms"]
        return row[key]

    summary = {}
    for key in (*STAGES, "through_first_navigation_ms"):
        columns = {arm: [elapsed(group[arm], key) for group in rounds] for arm in ARMS}
        # Pair before aggregating. Run order and raw samples remain in the artifact.
        ratios = [c / b for c, b in zip(columns["candidate"], columns["base"])]
        noise = [a / c for a, c in zip(columns["control"], columns["candidate"])]
        row = summary[key] = {"median_ms": {arm: median(values) for arm, values in columns.items()},
                              "p95_ms": {arm: sorted(values)[ceil(.95 * len(values)) - 1]
                                         for arm, values in columns.items()},
                              "candidate_over_base": median(ratios),
                              "control_over_candidate_range": [min(noise), max(noise)]}
        if key in TARGETS:
            row["within_target"] = {arm: sum(v <= TARGETS[key] for v in values)
                                    for arm, values in columns.items()}
    return summary


def paired_sessions(trees, inputs, schedule):
    # Keep the two modes adjacent for each revision. Reverse their order each
    # round so each arm experiences both positions equally over six rounds.
    requested, ordinary, sequence = [], [], []
    for index, order in enumerate(schedule):
        rows = {True: {}, False: {}}
        modes = (True, False) if index % 2 == 0 else (False, True)
        sequence.append(["requested" if preview else "ordinary" for preview in modes])
        for arm in order:
            for preview in modes:
                rows[preview][arm] = session(trees[arm], inputs, preview)
        requested.append(rows[True])
        ordinary.append(rows[False])
    summary = summarize(requested)
    baseline = summarize(ordinary, ordinary=True)
    costs = {}
    for key in ("open_entry_ms", "open_import_ms", "open_ms", "reopen_ms", "reopen_navigation_ms"):
        costs[key] = {}
        for arm in ARMS:
            pairs = [(on[arm][key], off[arm][key]) for on, off in zip(requested, ordinary, strict=True)]
            costs[key][arm] = {"median_delta_ms": median(a - b for a, b in pairs),
                               "median_ratio": median(a / b for a, b in pairs)}
    return {"rounds": requested, "summary": summary, "ordinary_rounds": ordinary,
            "ordinary_summary": baseline, "mode_order": sequence, "requested_over_ordinary": costs}


class ProfileClient(bench.Client):
    """Retain the client's actual wait windows only in instrumented sessions."""
    def __init__(self, *, windows, **options):
        self.windows = windows
        self.launch_ns = perf_counter_ns()
        super().__init__(**options)

    def write(self, message):
        method = message["method"]
        if "id" in message or method in ("textDocument/didOpen", "textDocument/didChange"):
            self.windows.append({"method": method, "begin_ns": perf_counter_ns()})
            if method == "initialize":
                self.windows[-1]["launch_ns"] = self.launch_ns
        super().write(message)

    def _wait_for(self, matches, description):
        response = super()._wait_for(matches, description)
        end = perf_counter_ns()
        self.windows[-1].setdefault("first_ns", end)
        self.windows[-1]["end_ns"] = end
        return response


def align_waits(events, windows):
    """Intersect server work with each wait on the host's monotonic clock.

    A previous handler can still run after publishing. The reader thread
    can be blocked during collection, so inbox arrival is too late to time it.
    """
    previous = None
    waits = iter(windows)
    for event in events:
        if event["method"] not in ("initialized", "textDocument/didClose"):
            window = next(waits, None)
            start = event["begin_ns"]
            if (not window or window["method"] != event["method"]
                    or not window["begin_ns"] <= start <= window["first_ns"] <= window["end_ns"]):
                raise ValueError(f"unmatched client wait for {event['method']}")
            begin = window["begin_ns"]

            def overlap(left, right):
                return max(0, min(start, right) - max(begin, left)) / 1e6

            result = event["client_wait"] = {
                "first_ms": (window["first_ns"] - begin) / 1e6,
                "complete_ms": (window["end_ns"] - begin) / 1e6,
                "before_handler_ms": (start - begin) / 1e6}
            if "launch_ns" in window:
                result["launch_to_ready_ms"] = (window["end_ns"] - window["launch_ns"]) / 1e6
            if previous:
                result["previous_handler_ms"] = overlap(previous["begin_ns"], previous["end_ns"])
                idle = previous.get("following_idle", {})
                result["idle_ms"] = overlap(idle["begin_ns"], idle["end_ns"]) if idle else 0
                for name in ("collect", "finish_analyses", "quiet"):
                    spans = idle.get("timings", {}).get(name, {}).get("intervals_ns", ())
                    result[f"idle_{name}_ms"] = sum(overlap(*span) for span in spans)
        previous = event
    if next(waits, None) is not None:
        raise ValueError("unmatched trailing client wait")


def profile(tree, root, inputs, preview, output):
    command = [sys.executable, str(Path(__file__).resolve().with_name("profile_lsp_open.py")), str(root), str(output)]
    windows = []
    row = session(tree, inputs, preview, command=command, client=partial(ProfileClient, windows=windows))
    trace = json.loads(output.read_text())
    align_waits(trace["inputs"], windows)
    openings = [event for event in trace["inputs"] if event["method"] == "textDocument/didOpen"]
    if len(trace["opens"]) != 3 or len(openings) != 3:
        raise ValueError("expected entry, import and reopened import profiles")
    return {"syntax_preview": row["syntax_preview"], **trace}


def module_costs(tree, root, inputs, output):
    worker = Path(__file__).resolve().with_name("profile_lsp_modules.py")
    session(tree, inputs, False, command=[sys.executable, str(worker), str(root), str(output)])
    modules = json.loads(output.read_text())
    if not modules or "main.crk" not in modules:
        raise ValueError(f"{root.name}: missing cold entry work")
    return modules


def compare(base, candidate, samples, *, profile_open=False):
    schedule = orders(samples)
    trees = {"base": base, "candidate": candidate, "control": candidate}
    commits = {arm: subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()
               for arm, tree in trees.items()}
    projects = {}
    with tempfile.TemporaryDirectory() as directory:
        for name in bench.PROJECTS:
            root = Path(directory).resolve() / name
            shutil.copytree(candidate / "applications" / name, root)
            inputs = oracle(root)
            projects[name] = paired_sessions(trees, inputs, schedule)
            if profile_open:
                projects[name]["profiles"] = {
                    arm: {mode: profile(trees[arm], root, inputs, mode == "requested",
                                        root.parent / f"{name}-{arm}-{mode}.json")
                          for mode in ("ordinary", "requested")}
                    for arm in ("base", "candidate")}
                projects[name]["cold_modules"] = {
                    arm: module_costs(trees[arm], root, inputs, root.parent / f"{name}-{arm}-modules.json")
                    for arm in ("base", "candidate")}
    return {"format": "crank.editor-pairs.v3", "commits": commits, "samples": samples,
            "targets_ms": TARGETS, "projects": projects}


def bundled_overlap(projects, arm):
    """Measure the common dependency closure with and without matching module slots."""
    rows = {project: data["cold_modules"][arm] for project, data in projects.items()}
    common = set.intersection(*(set(row) for row in rows.values())) if rows else set()
    matching, stable = set(), set()
    for path in common:
        facts = [row[path].get("bundle") for row in rows.values()]
        if not all(facts): continue
        without_slot = [{k: v for k, v in fact.items() if k != "slot"} for fact in facts]
        if any(value != without_slot[0] for value in without_slot): continue
        matching.add(path)
        if all(value == facts[0] for value in facts): stable.add(path)
    for paths in (matching, stable):
        # Fail closed if a dependency was absent, changed or recorded too late
        # for the opening store's initial module table.
        first = next(iter(rows.values()), {})
        while True:
            missing = {p for p in paths if not paths.issuperset(first[p]["bundle"]["dependencies"])}
            if not missing: break
            paths -= missing

    def cost(row, paths):
        return sum(row[p]["other_ms"] + sum(value["ms"] for key, value in row[p].items()
                                            if key not in {"other_ms", "bundle"}) for p in sorted(paths))

    return {key: dict(paths=sorted(paths), ms={name: cost(row, paths) for name, row in rows.items()})
            for key, paths in (("matching", matching), ("stable_slots", stable))}


def body_costs(modules):
    """Exclusive first-entry checks by consumer, excluding lowering and headers."""
    rows = []
    for path, module in modules.items():
        phases = {key: value["ms"] for key, value in module.items()
                  if key == "Checker.block" or key.startswith("body/Checker.")}
        if not phases:
            continue
        total = sum(phases.values())
        block, expr, call, contextual = (phases.pop(key, 0) for key in
            ("Checker.block", "body/Checker.expr", "body/Checker.call", "body/Checker.check_as"))
        rows.append((path, total, block, expr, call, contextual, sum(phases.values())))
    return sorted(rows, key=lambda row: (-row[1], row[0]))


def consumer_costs(modules):
    """Exclusive method work by module under check, regardless of the declaration's source."""
    for group, bundled in (("bundled", True), ("other", False)):
        consumers = {path: module for path, module in modules.items() if ("bundle" in module) == bundled}
        def metric(name, field="ms"):
            return sum(module[name][field] for module in consumers.values() if name in module)

        yield (group, len(consumers), sum(row[1] for row in body_costs(consumers)),
               metric("Lowerer.node", "calls"), metric("Lowerer.node"),
               metric("Lowerer.subst", "calls"), metric("Lowerer.subst"),
               metric("Lowerer.specialize"), metric("Lowerer._copy_function"),
               metric("Lowerer._can_transfer_owned_function") + metric("Lowerer._attach_function_instance_id"),
               metric("lower/pass/specialization"))


def lowering_costs(modules):
    """Split the previously unassigned Lowerer._lower time for each consumer."""
    rows = []
    for path, module in modules.items():
        if "Lowerer._lower" not in module:
            continue
        other = module["Lowerer._lower"]["ms"]
        phases = sorted(((key.removeprefix("lower/pass/"), row["ms"])
                         for key, row in module.items() if key.startswith("lower/pass/")),
                        key=lambda item: (-item[1], item[0]))
        rows.append((path, other + sum(ms for _, ms in phases), other, phases))
    return sorted(rows, key=lambda row: (-row[1], row[0]))


def report(result):
    print("### Interleaved editor sessions")
    print(f"Each arm uses {result['samples']} fresh servers per project per mode. The control repeats the candidate.")
    print("Times are medians in ms. Ratios pair sessions before taking the median. Targets are advisory.")
    print("First entry, import and reopen end at syntax feedback when negotiated, otherwise full diagnostics.")
    print("Reopen keeps the entry open and excludes close and its navigation barrier.")
    for project, data in result["projects"].items():
        sources = ["syntax" if data["rounds"][0][arm]["syntax_preview"] else "full" for arm in ARMS]
        print(f"- {project} first response (base/candidate/control) — {'/'.join(sources)}")
    print()
    print("Through first navigation sums opening, editing and both lookups within each session.")
    print("Repeat comparisons within the observed control range before attributing a speedup.")
    print()
    print("| Project | Stage | Base | Candidate | Control | Candidate/base | Control/candidate range | Within target (base/candidate/control) |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for project, data in result["projects"].items():
        for key, row in data["summary"].items():
            times = " | ".join(f"{row['median_ms'][arm]:.2f}" for arm in ARMS)
            lo, hi = row["control_over_candidate_range"]
            target = "—"
            if key in TARGETS:
                counts = "/".join(str(row["within_target"][arm]) for arm in ARMS)
                target = f"≤{TARGETS[key]} ms · {counts}"
            stage = key.removesuffix("_ms").replace("_", " ")
            print(f"| {project} | {stage} | {times} | {row['candidate_over_base']:.3f} | {lo:.3f}–{hi:.3f} | {target} |")

    print()
    print("### Ordinary diagnostics and cost of requesting preview")
    print("With six samples, nearest-rank p95 is the maximum. Deltas and ratios pair adjacent sessions.")
    print("A base without preview measures the cost of an ignored request.")
    print()
    print("| Project | Stage | Ordinary median base/candidate/control | Ordinary candidate/base | Ordinary control/candidate range | Candidate p95 ordinary/requested | Requested minus ordinary ms base/candidate/control | Requested/ordinary base/candidate/control |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for project, data in result["projects"].items():
        for key, costs in data["requested_over_ordinary"].items():
            ordinary = data["ordinary_summary"][key]
            values = "/".join(f"{ordinary['median_ms'][arm]:.2f}" for arm in ARMS)
            low, high = ordinary["control_over_candidate_range"]
            tails = "/".join(f"{data[name][key]['p95_ms']['candidate']:.2f}"
                             for name in ("ordinary_summary", "summary"))
            delta = "/".join(f"{costs[arm]['median_delta_ms']:+.2f}" for arm in ARMS)
            ratios = "/".join(f"{costs[arm]['median_ratio']:.3f}" for arm in ARMS)
            print(f"| {project} | {key} | {values} | {ordinary['candidate_over_base']:.3f} | "
                  f"{low:.3f}–{high:.3f} | {tails} | {delta} | {ratios} |")

    if any("profiles" in data for data in result["projects"].values()):
        print()
        print("### Separate instrumented openings")
        print("Counts cover each didOpen handler. Disk counts cover freshness probes only.")
        print()
        print("Client waits and overlap before handler entry use the same host clock. Idle GC is part of idle time.")
        print("| Project | Arm | Client | Stage | Syntax ms | Freshness reads/stats | Parses | Rechecked/reused | First/full ms | Before handler ms | Idle/GC ms |")
        print("| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for project, data in result["projects"].items():
            for arm, modes in data["profiles"].items():
                for mode, trace in modes.items():
                    openings = [event for event in trace["inputs"] if event["method"] == "textDocument/didOpen"]
                    for stage, event in zip(("entry", "import", "reopen"), openings, strict=True):
                        wait = event["client_wait"]
                        preview = event["timings"].get("_preview_open", {}).get("ms", 0)
                        reads, stats, parses = (sum(file.get(field, {}).get("calls", 0)
                                                    for file in event["files"].values())
                                                for field in ("read_bytes", "stat", "program"))
                        checks, reuse = (sum(len(store[key]) for store in event["stores"])
                                         for key in ("rechecked", "reused"))
                        print(f"| {project} | {arm} | {mode} | {stage} | {preview:.2f} | "
                              f"{reads}/{stats} | {parses} | {checks}/{reuse} | "
                              f"{wait['first_ms']:.2f}/{wait['complete_ms']:.2f} | {wait['before_handler_ms']:.2f} | "
                              f"{wait['idle_ms']:.2f}/{wait['idle_collect_ms']:.2f} |")

        print()
        print("### Cold module work on separate ordinary servers")
        print("Exclusive times in ms. Body queries are separate from headers. Lowering has its own prefix.")
        print()
        print("| Project | Method | Base calls | Candidate calls | Base ms | Candidate ms |")
        print("| --- | --- | ---: | ---: | ---: | ---: |")
        for project, data in result["projects"].items():
            modules = data["cold_modules"]
            methods = {key for arm in modules.values() for module in arm.values() for key in module
                       if key not in {"other_ms", "bundle"}}
            for method in sorted(methods):
                totals = []
                for metric in ("calls", "ms"):
                    for arm in ("base", "candidate"):
                        values = [module[method][metric] for module in modules[arm].values() if method in module]
                        totals.append(format(sum(values), ".2f" if metric == "ms" else "d") if values else "—")
                print(f"| {project} | {method} | " + " | ".join(totals) + " |")

        print()
        print("### First entry checking and specialization by consumer")
        print("Bundled rows count modules marked as candidate inputs by the opening store. Other rows include")
        print("application modules and any unmarked dependencies. These are separate traced runs, not cache savings.")
        print("Exclusive ms exclude nested hooks. Node and substitution counts include recursive calls inside")
        print("the specialization pass. The last column is the time left in that pass outside all hooks.")
        print("| Project | Arm | Consumer | Files | Source bodies | Nodes | Node ms | Substitutions | Subst ms | "
              "Specialize | Copy | Transfer and ID | Remaining |")
        print("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for project, data in result["projects"].items():
            for arm, modules in data["cold_modules"].items():
                for group, files, bodies, nodes, node_ms, substs, subst_ms, *times in consumer_costs(modules):
                    print(f"| {project} | {arm} | {group} | {files} | {bodies:.2f} | {nodes} | {node_ms:.2f} | "
                          f"{substs} | {subst_ms:.2f} | " + " | ".join(f"{ms:.2f}" for ms in times) + " |")
        print()
        print("### First entry lowering by consuming module")
        print("Exclusive pass times and remaining Lowerer._lower time on separate instrumented servers.")
        print("Subtotals exclude nested method rows such as specialization copies and checker calls.")
        print("| Project | Arm | Consumer | Subtotal ms | Other ms | Three largest passes (ms) |")
        print("| --- | --- | --- | ---: | ---: | --- |")
        for project, data in result["projects"].items():
            for arm, modules in data["cold_modules"].items():
                for path, total, other, phases in lowering_costs(modules)[:3]:
                    largest = ", ".join(f"{name} {ms:.2f}" for name, ms in phases[:3])
                    print(f"| {project} | {arm} | {path} | {total:.2f} | {other:.2f} | {largest} |")
        print()
        print("### First entry diagnostics by source function checking cost")
        print("Three busiest consuming modules per arm, excluding lowering. Times include instrumentation overhead.")
        print("Each phase excludes nested phases. The JSON groups calls and exclusive ms by declaration location.")
        print("| Project | Arm | Consumer | Total ms | Block | Expression | Call | Contextual check | Type queries |")
        print("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for project, data in result["projects"].items():
            for arm, modules in data["cold_modules"].items():
                for path, *values in body_costs(modules)[:3]:
                    print(f"| {project} | {arm} | {path} | " + " | ".join(f"{v:.2f}" for v in values) + " |")
        print()
        print("### Common bundled work in separate cold profiles")
        print("Exclusive ms in each matching closure. These are costs before any reuse.")
        print()
        print("| Arm | Closure | Modules | " + " | ".join(result["projects"]) + " |")
        print("| --- | --- | ---: | " + " | ".join("---:" for _ in result["projects"]) + " |")
        for arm in ("base", "candidate"):
            for key, row in bundled_overlap(result["projects"], arm).items():
                times = " | ".join(f"{value:.2f}" for value in row["ms"].values())
                print(f"| {arm} | {key} | {len(row['paths'])} | {times} |")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=6)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profile-open", action="store_true", help="trace each revision and mode separately")
    args = parser.parse_args()
    result = compare(args.base.resolve(), bench.ROOT, args.samples, profile_open=args.profile_open)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    report(result)


if __name__ == "__main__":
    main()
