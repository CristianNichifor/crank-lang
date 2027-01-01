"""Interleave fresh stdio editor processes with an independent same-revision control.

    python tools/bench/editor_pairs.py --base ../base --samples 6 --output editor-pairs.json

Run in the candidate checkout. All three arms use a shared temporary copy
of its application sources and the same fresh whole-analysis oracle. Six
rounds cover every ordering once, with 18 new servers per project. Opening
starts after initialization and ends at the imported file's diagnostics.
Inspect open plus edit plus navigation together for displaced latency.
The control range describes these observations only. Repeat a comparison
that overlaps this range before crediting an improvement.
"""
import argparse
from functools import partial
import json
from math import isclose, isfinite
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
import tempfile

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


def session(tree, inputs):
    factory = partial(bench.Client, cwd=tree, command=[sys.executable, str(tree / "crank"), "lsp"])
    return bench.edit_before_navigation(*inputs, timeout=60, client_factory=factory,
                                        references_first=True, undo=True, opening_detail=True)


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


def summarize(rounds):
    schedule = orders(len(rounds))
    previews = {}
    for order, group in zip(schedule, rounds, strict=True):
        if tuple(group) != order:
            raise ValueError("incomplete or out-of-order editor comparison")
        for arm, row in group.items():
            bench._cold_timings(arm, row, "paired", split=True, order=bench.NAVIGATION[::-1])
            preview = row.get("syntax_preview")
            if (type(preview) is not bool or previews.setdefault(arm, preview) != preview
                    or (arm != "base" and not preview)):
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
                              "candidate_over_base": median(ratios),
                              "control_over_candidate_range": [min(noise), max(noise)]}
        if key in TARGETS:
            row["within_target"] = {arm: sum(v <= TARGETS[key] for v in values)
                                    for arm, values in columns.items()}
    return summary


def compare(base, candidate, samples):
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
            rounds = [{arm: session(trees[arm], inputs) for arm in order} for order in schedule]
            projects[name] = {"rounds": rounds, "summary": summarize(rounds)}
    return {"format": "crank.editor-pairs.v2", "commits": commits, "samples": samples,
            "targets_ms": TARGETS, "projects": projects}


def report(result):
    print("### Interleaved editor sessions")
    print(f"Each arm uses {result['samples']} fresh servers per project. The control repeats the candidate.")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=6)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = compare(args.base.resolve(), bench.ROOT, args.samples)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    report(result)


if __name__ == "__main__":
    main()
