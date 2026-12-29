"""Profile definition and references after opening and editing real Crank projects.

    python3 tools/bench/profile_lsp_navigation.py --output outputs/lsp-navigation.json

The in-process server excludes transport and handles open and edit notifications
before timing navigation. Definition runs before references at each revision,
as in benchmark_lsp. The first edit and each later edit move the declaration
to a distinct line while keeping the source valid. The JSON includes every
workspace entry actually analysed, and the table shows the three slowest
entries per request. Navigation results use relative paths and LSP ranges
so reports from different checkouts can be compared. For unopened importers,
setup includes discovery, source reads and initial parsing. Checking includes
validation and rechecking after setup. Index time covers IndexStore.index.
The remaining module time includes store selection and assembling the answer.
After the final edit, five unchanged request pairs isolate warm lookup costs.
The first pair remains in unchanged, followed by repeated_unchanged. Each
median and range in unchanged_summary includes all five pairs. Notifications
for each open and moving edit are measured separately, including the number
and duration of whole-program checks and discovery calls. On servers that
report syntax reuse, counts cover module and index checks only. Index
rechecks count extra module passes needed to recover resolved spans. The totals
include loader timings and ordinary workspace analysis on the first query.
Incremental importer discovery remains part of module setup. The CLI ends
by adding a missing import to the dependency in memory and then removing it.
These requests follow the warm samples so recovery work cannot warm up
the earlier stages. In CI, the base checkout takes the candidate report
as --compare. Only the candidate must reuse its importer from the first
request. The combined totals include open notifications and navigation,
then one or all moving edits with their notifications and navigation.
Each notification records diagnostic_starts for requested new stores, even
when they fall back, and diagnostic_rechecks by open entry. Counts cover
only completed incremental checks. A missing entry means no incremental
answer, while zero means the store answered without rechecking a module.
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import shutil
from statistics import median
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crank_lang.tooling.lsp_index import IndexStore
from crank_lang.tooling.lsp_store import BufferStore
from crank_lang.tooling.lsp_server import LineIndex, OverlayLoader, Server, path_from_uri, uri_from_path
from tools.bench.benchmark_lsp import NAVIGATION, PROJECTS, ROOT, open_document


class NavigationServer(Server):
    def __init__(self, workload):
        super().__init__(io.BytesIO())
        self.workload = workload.resolve()
        self.in_workspace_scan = False
        self.reset_timings()

    def _analyse(self, path, *args, **kwargs):
        scope = "workspace" if self.in_workspace_scan else "outside_workspace"
        start = perf_counter_ns()
        try:
            return super()._analyse(path, *args, **kwargs)
        finally:
            elapsed = perf_counter_ns() - start
            self.analysis_ns[scope] += elapsed
            self.analysis_calls[scope] += 1
            if self.in_workspace_scan:
                calls, duration = self.workspace_entries.get(path, (0, 0))
                self.workspace_entries[path] = calls + 1, duration + elapsed

    def _importer_references(self, path, **options):
        # The base revision can predate this optional server path.
        whole = self.analysis_ns["workspace"]
        held = self.reference_stores.held
        previous = held[path][0] if path in held else None
        # Only instrument this importer in the single-threaded driver. The
        # open document stores also use BufferStore and IndexStore.
        def timed(cls, method, phase):
            original = getattr(cls, method)

            def measure(instance, *args, **kwargs):
                start = perf_counter_ns()
                try:
                    return original(instance, *args, **kwargs)
                finally:
                    self.phase_ns[phase] += perf_counter_ns() - start
                    if phase == "check":
                        self.rechecked += len(instance.rechecked)

            return patch.object(cls, method, measure)

        with (timed(BufferStore, "_start", "setup"),
              timed(BufferStore, "check_resident", "check"),
              timed(IndexStore, "index", "index")):
            start = perf_counter_ns()
            result = super()._importer_references(path, **options)
            # Exclude an ordinary fallback already charged by _analyse.
            self.module_ns += perf_counter_ns() - start - (self.analysis_ns["workspace"] - whole)
        self.module_attempts += 1
        if result is not None and path in self.reference_stores.held:
            self.module_answers += 1
            if previous is held[path][0]:
                self.module_reused += 1
        return result

    def _workspace_analyses(self, *args, **kwargs):
        self.in_workspace_scan = True
        start = perf_counter_ns()
        try:
            return super()._workspace_analyses(*args, **kwargs)
        finally:
            self.workspace_ns += perf_counter_ns() - start
            self.in_workspace_scan = False

    def reset_timings(self):
        self.analysis_ns = {"workspace": 0, "outside_workspace": 0}
        self.analysis_calls = dict.fromkeys(self.analysis_ns, 0)
        self.module_ns = self.module_answers = self.module_attempts = self.module_reused = 0
        self.phase_ns = dict.fromkeys(("setup", "check", "index"), 0)
        self.rechecked = 0
        self.workspace_ns = 0
        self.workspace_entries = {}

    def workspace_entry_report(self):
        entries = {}
        for path, (calls, elapsed) in self.workspace_entries.items():
            entry = Path(path)
            name = (entry.relative_to(self.workload).as_posix()
                    if entry.is_relative_to(self.workload) else "<outside project>")
            totals = entries.setdefault(name, {"calls": 0, "ms": 0.0})
            totals["calls"] += calls
            totals["ms"] += elapsed / 1e6
        return dict(sorted(entries.items()))

    def locations(self, result):
        locations = []
        for location in result or ():
            path = Path(path_from_uri(location["uri"]))
            if not path.is_relative_to(self.workload):
                raise AssertionError(f"{self.workload.name}: navigation returned an external location")
            locations.append({"path": path.relative_to(self.workload).as_posix(), "range": location["range"]})

        def position_key(location):
            start, end = location["range"]["start"], location["range"]["end"]
            return location["path"], start["line"], start["character"], end["line"], end["character"]

        return sorted(locations, key=position_key)

    def _timed_handle(self, method, params):
        """Measure whole-program discovery even when reuse skips the check."""
        self.reset_timings()
        timing = {"discoveries": 0, "discovery_ms": 0.0, "whole_checks": 0, "whole_check_ms": 0.0}

        def timed(name, count, duration, cls=OverlayLoader):
            original = getattr(cls, name)

            def measure(loader, *args, **kwargs):
                timing[count] += 1
                start = perf_counter_ns()
                try:
                    return original(loader, *args, **kwargs)
                finally:
                    timing[duration] += (perf_counter_ns() - start) / 1e6

            return patch.object(cls, name, measure)

        # This driver also runs unmodified against the base checkout.
        cache = self.parse_cache
        counts = {key: getattr(cache, key) for key in ("store_hits", "store_misses") if hasattr(cache, key)}
        timing.update(index_rechecks=0, index_recheck_ms=0.0)
        with (timed("_recheck", "index_rechecks", "index_recheck_ms", IndexStore),
              timed("discover", "discoveries", "discovery_ms"),
              timed("check", "whole_checks", "whole_check_ms")):
            start = perf_counter_ns()
            result = self.handle({"method": method, "params": params})
            total = perf_counter_ns() - start
        timing["parse_reuse"] = {key: getattr(cache, key) - start_count for key, start_count in counts.items()} or None
        timing["total_ms"] = total / 1e6
        timing["analyses"] = sum(self.analysis_calls.values())
        return result, total, timing

    def notify(self, method, params):
        # Only the open stores answer diagnostics. Count completed checks
        # during this notification, never stale work from a retained store
        # or a later reference request. Both checkouts expose Stores.check.
        original = self.stores.check
        counts, starts = {}, []

        def check(entry, buffers, make, *args, **kwargs):
            if make:
                starts.append(entry)
            result = original(entry, buffers, make, *args, **kwargs)
            if result is not None:
                counts[entry] = counts.get(entry, 0) + len(result[0].modules)
            return result

        with patch.object(self.stores, "check", check):
            _, _, timing = self._timed_handle(method, params)
        timing["diagnostic_starts"] = [Path(path).relative_to(self.workload).as_posix() for path in starts]
        timing["diagnostic_rechecks"] = {
            Path(path).relative_to(self.workload).as_posix(): count for path, count in sorted(counts.items())
        }
        return timing

    def measure(self, method, params):
        result, total, timing = self._timed_handle(method, params)
        phases = self.phase_ns.copy()
        phases["check"] -= phases["setup"]  # check_resident includes _start
        phases["other"] = self.module_ns - sum(phases.values())
        stores = getattr(self, "reference_stores", None)
        retained = sorted(Path(path).relative_to(self.workload).as_posix() for path in stores.held) if stores else []
        return result, {
            **timing,
            "analysis": {scope: {"calls": self.analysis_calls[scope], "ms": ns / 1e6}
                         for scope, ns in self.analysis_ns.items()},
            "workspace_entries": self.workspace_entry_report(),
            "locations": self.locations(result),
            "module_analysis": {"attempts": self.module_attempts, "answers": self.module_answers,
                                "retained": retained, "reused": self.module_reused,
                                "ms": self.module_ns / 1e6, "rechecked": self.rechecked,
                                "phase_ms": {name: ns / 1e6 for name, ns in phases.items()}},
            "workspace_scan_ms": (self.workspace_ns - self.analysis_ns["workspace"] - self.module_ns) / 1e6,
            "lookup_ms": (total - self.workspace_ns - self.analysis_ns["outside_workspace"]) / 1e6,
        }


def unchanged_summary(samples):
    def stats(values):
        return {"min": min(values), "median": median(values), "max": max(values)}

    summary = {}
    for request in ("definition", "references"):
        rows = [sample[request] for sample in samples]
        summary[request] = {key: stats([row[key] for row in rows])
                            for key in ("total_ms", "workspace_scan_ms", "lookup_ms")}
        summary[request]["module_ms"] = stats([row["module_analysis"]["ms"] for row in rows])
    return summary


def profile_project(workload, edited_name, anchor, repeated_edits=3, *, server_factory=NavigationServer,
                    unchanged_samples=5, recovery=False):
    if unchanged_samples < 1:
        raise ValueError("at least one unchanged sample is required")
    main, edited = workload / "main.crk", workload / edited_name
    main_text, original = main.read_text(), edited.read_text()
    main_uri, edited_uri = map(uri_from_path, (main, edited))
    navigation = {
        "textDocument": {"uri": main_uri},
        "position": LineIndex(main_text).position(
            main_text.index(anchor) + anchor.rindex(".") + 1, "utf-16"),
        "context": {"includeDeclaration": True},
    }
    server = server_factory(workload)
    server.handle({"method": "initialize", "params": {"rootUri": uri_from_path(workload)}})
    notifications = {
        "open main": server.notify("textDocument/didOpen", open_document(main_uri, main_text)),
        "open dependency": server.notify("textDocument/didOpen", open_document(edited_uri, original)),
    }

    def sample(*, missing=False):
        (definition, definition_timing), (references, references_timing) = (
            server.measure(method, navigation) for method in NAVIGATION
        )
        if missing:
            if definition or references:
                raise AssertionError(f"{workload.name}: stale navigation through a missing import")
        elif (not definition or definition[0]["uri"] != edited_uri or not references
              or definition[0] not in references or not any(site["uri"] == main_uri for site in references)):
            raise AssertionError(f"{workload.name}: navigation did not resolve to {edited_name} and its uses")
        return (definition[0] if definition else None), {"definition": definition_timing, "references": references_timing}

    previous, opened = sample()
    edits, edit_notifications = [], []
    for edit in range(1, repeated_edits + 2):
        moved = "// Move the declaration in the editor.\n" * edit + original
        edit_notifications.append(server.notify("textDocument/didChange", {
            "textDocument": {"uri": edited_uri, "version": edit + 1},
            "contentChanges": [{"text": moved}],
        }))
        definition, timing = sample()
        old_line = previous["range"]["start"]["line"]
        if definition["range"]["start"]["line"] != old_line + 1:
            raise AssertionError(f"{workload.name}: edit {edit} did not move the definition one line")
        previous = definition
        edits.append(timing)
    unchanged = []
    for index in range(1, unchanged_samples + 1):
        _, timing = sample()
        for request in timing:
            if timing[request]["locations"] != edits[-1][request]["locations"]:
                raise AssertionError(f"{workload.name} unchanged {index}: {request} locations changed without an edit")
        unchanged.append(timing)
    report = {"open": opened, "first_valid_edit": edits[0], "repeated_valid_edits": edits[1:],
              "edit_notifications": edit_notifications,
              "unchanged": unchanged[0], "repeated_unchanged": unchanged[1:],
              "unchanged_summary": unchanged_summary(unchanged), "notifications": notifications}
    if recovery:
        # Break the dependency so the unchanged importer cannot fall back
        # to a definition from its own last good buffer. The memory replay
        # closes the dependency directly after its unchanged sample.
        # Keep the optional module header before all imports.
        start = moved.index(original)
        if original.startswith("module "):
            start += original.index("\n") + 1
        broken = moved[:start] + 'import "project:missing_navigation_module"\n' + moved[start:]
        path = path_from_uri(edited_uri)
        for version, (stage, source) in enumerate((("missing", broken), ("repair", moved)), len(edits) + 2):
            notifications[stage] = server.notify("textDocument/didChange", {
                "textDocument": {"uri": edited_uri, "version": version},
                "contentChanges": [{"text": source}],
            })
            _, report[stage] = sample(missing=stage == "missing")
            issues = server.published[path].get(path, ())
            if bool(issues) != (stage == "missing"):
                raise AssertionError(f"{workload.name} {stage}: unexpected dependency diagnostics")
            notifications[stage]["diagnostics"] = [{"code": d["code"], "range": d["range"]} for d in issues]
        for request in report["repair"]:
            if report["repair"][request]["locations"] != edits[-1][request]["locations"]:
                raise AssertionError(f"{workload.name}: {request} locations changed after repair")
    return report


def markdown(projects):
    lines = ["Whole-program discovery and checks are included in each total. Definition runs before references.", "",
             "| Project | Stage | Total ms | Analyses | Discoveries / ms | Whole checks / ms |",
             "| --- | --- | ---: | ---: | ---: | ---: |"]
    for name, project in projects.items():
        stages = dict(project["notifications"])
        for request, timing in project["open"].items():
            stages[f"first {request}"] = timing
        for stage in ("open main", "open dependency", "first definition", "first references", "missing", "repair"):
            if stage not in stages:
                continue
            timing = stages[stage]
            lines.append(f"| {name} | {stage} | {timing['total_ms']:.3f} | {timing['analyses']} | "
                         f"{timing['discoveries']} / {timing['discovery_ms']:.3f} | "
                         f"{timing['whole_checks']} / {timing['whole_check_ms']:.3f} |")
    lines.extend(["", "Moving edits including both navigation requests. Syntax counts cover module and index checks.", "",
                  "Diagnostic counts show modules rechecked per open entry. A dash means no incremental answer.", "",
                  "| Project | Edit | Notification ms | Definition ms | References ms | Combined ms | Syntax hits / misses | Index rechecks / ms | Diagnostic modules by entry |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"])
    for name, project in projects.items():
        edits = [project["first_valid_edit"], *project["repeated_valid_edits"]]
        for number, (notice, edit) in enumerate(zip(project["edit_notifications"], edits, strict=True), 1):
            requests = [notice, edit["definition"], edit["references"]]
            times = [row["total_ms"] for row in requests]
            cells = " | ".join(f"{ms:.3f}" for ms in times)
            reuse = [row["parse_reuse"] for row in requests]
            counts = "—"
            if all(reuse):
                counts = " / ".join(str(sum(row[key] for row in reuse)) for key in ("store_hits", "store_misses"))
            calls = sum(row["index_rechecks"] for row in requests)
            elapsed = sum(row["index_recheck_ms"] for row in requests)
            entries = ", ".join(f"`{path}` ({count})" for path, count in notice.get("diagnostic_rechecks", {}).items())
            lines.append(f"| {name} | {number} | {cells} | {sum(times):.3f} | {counts} | {calls} / {elapsed:.3f} | "
                         f"{entries or '—'} |")
    lines.extend(["",
        "| Project | Navigation stage | Request | Total ms | Workspace analysis calls / ms | Outside analysis calls / ms | Module answers / attempts / reused / ms | Setup / check / index ms | Modules rechecked | Scan only ms | Lookup ms | Slowest workspace entries (calls / ms) |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ])
    for name, project in projects.items():
        stages = [("Open", project["open"]), ("First valid edit", project["first_valid_edit"])]
        stages.extend((f"Later valid edit {i}", sample)
                      for i, sample in enumerate(project["repeated_valid_edits"], 1))
        stages.append(("Unchanged", project["unchanged"]))
        if "missing" in project:
            stages.extend((("Missing import", project["missing"]), ("Repair", project["repair"])))
        for stage, sample in stages:
            for request, timing in sample.items():
                workspace = timing["analysis"]["workspace"]
                outside = timing["analysis"]["outside_workspace"]
                module = timing["module_analysis"]
                phases = module["phase_ms"]
                entries = timing["workspace_entries"]
                slowest = sorted(entries, key=lambda path: (-entries[path]["ms"], path))[:3]
                evidence = ", ".join(
                    f"`{path}` ({entries[path]['calls']} / {entries[path]['ms']:.3f})"
                    for path in slowest
                )
                if len(entries) > len(slowest):
                    evidence += f", +{len(entries) - len(slowest)} more"
                lines.append(
                    f"| {name} | {stage} | {request} | {timing['total_ms']:.3f} | "
                    f"{workspace['calls']} / {workspace['ms']:.3f} | "
                    f"{outside['calls']} / {outside['ms']:.3f} | "
                    f"{module['answers']} / {module['attempts']} / {module['reused']} / {module['ms']:.3f} | "
                    f"{phases['setup']:.3f} / {phases['check']:.3f} / {phases['index']:.3f} | "
                    f"{module['rechecked']} | {timing['workspace_scan_ms']:.3f} | {timing['lookup_ms']:.3f} | {evidence or '—'} |"
                )
    lines.extend(["", "Unchanged navigation in ms, median (minimum–maximum)", "",
                  "| Project | Request | Samples | Total | Module | Scan only | Lookup |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: |"])
    for name, project in projects.items():
        count = 1 + len(project["repeated_unchanged"])
        for request, summary in project["unchanged_summary"].items():
            values = [summary[key] for key in ("total_ms", "module_ms", "workspace_scan_ms", "lookup_ms")]
            cells = " | ".join(f"{row['median']:.3f} ({row['min']:.3f}–{row['max']:.3f})" for row in values)
            lines.append(f"| {name} | {request} | {count} | {cells} |")
    return "\n".join(lines)


def verify_locations(projects, baseline):
    """Compare locations and recovery diagnostics, ignoring timing and analysis counts."""
    if projects.keys() != baseline.keys():
        raise ValueError("navigation projects differ")
    for name, project in projects.items():
        def stages(data):
            yield "open", data["open"]
            for index, stage in enumerate([data["first_valid_edit"], *data["repeated_valid_edits"]], 1):
                yield f"edit {index}", stage
            for index, stage in enumerate([data["unchanged"], *data.get("repeated_unchanged", ())], 1):
                yield f"unchanged {index}", stage
            if "missing" in data:
                yield "missing", data["missing"]
                yield "repair", data["repair"]

        for (label, current), (expected, base) in zip(stages(project), stages(baseline[name]), strict=True):
            if label != expected:
                raise ValueError(f"{name}: navigation stages differ")
            if label in ("missing", "repair"):
                if project["notifications"][label]["diagnostics"] != baseline[name]["notifications"][label]["diagnostics"]:
                    raise ValueError(f"{name} {label}: diagnostics differ from baseline")
            for request in ("definition", "references"):
                if current[request]["locations"] != base[request]["locations"]:
                    raise ValueError(f"{name} {label}: {request} locations differ from baseline")


def verify_reuse(projects):
    """Check the candidate's single importer slot independently of the base's policy."""
    for name, project in projects.items():
        stages = [("open", project["open"]), ("edit 1", project["first_valid_edit"])]
        stages.extend((f"edit {i}", stage) for i, stage in enumerate(project["repeated_valid_edits"], 2))
        stages.extend((f"unchanged {i}", stage)
                      for i, stage in enumerate([project["unchanged"], *project["repeated_unchanged"]], 1))
        # Only these two projects have an unopened importer using the queried name.
        expected = ["checks.crk"] if name in ("formatter", "kv") else []
        for label, stage in stages:
            request = stage["references"]
            module = request["module_analysis"]
            if (module["retained"] != expected or module["answers"] != len(expected)
                    or module["attempts"] != len(expected)):
                raise ValueError(f"{name} {label}: unexpected retained importer or answer count")
            if module["reused"] != (0 if label == "open" else len(expected)):
                raise ValueError(f"{name} {label}: unexpected importer reuse")
            if expected and ("checks.crk" in request["workspace_entries"]
                             or not any(site["path"] == "checks.crk" for site in request["locations"])):
                raise ValueError(f"{name} {label}: missing importer references or duplicate workspace analysis")
            if label.startswith("unchanged") and module["rechecked"]:
                raise ValueError(f"{name} {label}: unchanged importer rechecked")


def combined_ms(project):
    """Sum disjoint notification and request timings, excluding warm samples and recovery."""
    opened = sum(project["notifications"][key]["total_ms"] for key in ("open main", "open dependency"))
    opened += sum(row["total_ms"] for row in project["open"].values())
    stages = [project["first_valid_edit"], *project["repeated_valid_edits"]]
    edits = [notice["total_ms"] + sum(row["total_ms"] for row in stage.values())
             for notice, stage in zip(project["edit_notifications"], stages, strict=True)]
    return {"open": opened, "open_plus_first_edit": opened + edits[0], "open_plus_all_edits": opened + sum(edits)}


def comparison_markdown(base, candidate):
    lines = ["", "Combined navigation in ms including notifications, definition and references. "
             "Warm samples and recovery are excluded. Delta is candidate minus base.", "",
             "| Project | Stage | Base ms | Candidate ms | Delta ms |",
             "| --- | --- | ---: | ---: | ---: |"]
    for name, project in base.items():
        after = combined_ms(candidate[name])
        for stage, before in combined_ms(project).items():
            current = after[stage]
            lines.append(f"| {name} | {stage.replace('_', ' ')} | {before:.3f} | {current:.3f} | "
                         f"{current - before:+.3f} |")
    lines.extend(["", "Modules rechecked for first edit diagnostics by open entry. "
                  "A dash means no incremental answer.", "",
                  "| Project | Entry | Base modules | Candidate modules |",
                  "| --- | --- | ---: | ---: |"])
    for name, project in base.items():
        before = project["edit_notifications"][0].get("diagnostic_rechecks", {})
        after = candidate[name]["edit_notifications"][0].get("diagnostic_rechecks", {})
        for path in sorted(before.keys() | after.keys()):
            lines.append(f"| {name} | `{path}` | {before.get(path, '—')} | {after.get(path, '—')} |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compare", type=Path,
                        help="Compare this base run with a candidate profile and validate candidate reuse")
    args = parser.parse_args()
    projects = {}
    with tempfile.TemporaryDirectory() as directory:
        for name, (edited, anchor) in PROJECTS.items():
            workload = Path(directory).resolve() / name
            shutil.copytree(ROOT / "applications" / name, workload)
            projects[name] = profile_project(workload, edited, anchor, recovery=True)
            projects[name]["combined_ms"] = combined_ms(projects[name])

    args.output.parent.mkdir(parents=True, exist_ok=True)
    report = {"format": "crank.lsp-navigation-profile.v1", "projects": projects}
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(markdown(projects))
    if args.compare:
        candidate = json.loads(args.compare.read_text(encoding="utf-8"))["projects"]
        verify_locations(candidate, projects)
        verify_reuse(candidate)
        print(comparison_markdown(projects, candidate))
        print("\nAll definition and reference locations matched the comparison profile.")


if __name__ == "__main__":
    main()
