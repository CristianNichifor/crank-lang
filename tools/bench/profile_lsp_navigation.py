"""Profile definition and references after opening and editing real Crank projects.

    python3 tools/bench/profile_lsp_navigation.py --output outputs/lsp-navigation.json

The in-process server excludes transport and handles open and edit notifications
before timing navigation. Definition runs before references at each revision,
as in benchmark_lsp. The first edit and each later edit move the declaration
to a distinct line while keeping the source valid.
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crank_lang.tooling.lsp_server import LineIndex, Server, uri_from_path
from tools.bench.benchmark_lsp import NAVIGATION, PROJECTS, ROOT, open_document


class NavigationServer(Server):
    def __init__(self):
        super().__init__(io.BytesIO())
        self.in_workspace_scan = False
        self.reset_timings()

    def _analyse(self, *args, **kwargs):
        scope = "workspace" if self.in_workspace_scan else "outside_workspace"
        start = perf_counter_ns()
        try:
            return super()._analyse(*args, **kwargs)
        finally:
            self.analysis_ns[scope] += perf_counter_ns() - start
            self.analysis_calls[scope] += 1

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
        self.workspace_ns = 0

    def measure(self, method, params):
        self.reset_timings()
        start = perf_counter_ns()
        result = self.handle({"method": method, "params": params})
        total = perf_counter_ns() - start
        return result, {
            "total_ms": total / 1e6,
            "analysis": {scope: {"calls": self.analysis_calls[scope], "ms": ns / 1e6}
                         for scope, ns in self.analysis_ns.items()},
            "workspace_scan_ms": (self.workspace_ns - self.analysis_ns["workspace"]) / 1e6,
            "lookup_ms": (total - self.workspace_ns - self.analysis_ns["outside_workspace"]) / 1e6,
        }


def profile_project(workload, edited_name, anchor, repeated_edits=3):
    main, edited = workload / "main.crk", workload / edited_name
    main_text, original = main.read_text(), edited.read_text()
    main_uri, edited_uri = map(uri_from_path, (main, edited))
    navigation = {
        "textDocument": {"uri": main_uri},
        "position": LineIndex(main_text).position(
            main_text.index(anchor) + anchor.rindex(".") + 1, "utf-16"),
        "context": {"includeDeclaration": True},
    }
    server = NavigationServer()
    server.handle({"method": "initialize", "params": {"rootUri": uri_from_path(workload)}})
    for uri, source in ((main_uri, main_text), (edited_uri, original)):
        server.handle({"method": "textDocument/didOpen", "params": open_document(uri, source)})

    def sample():
        (definition, definition_timing), (references, references_timing) = (
            server.measure(method, navigation) for method in NAVIGATION
        )
        if (not definition or definition[0]["uri"] != edited_uri or not references
                or definition[0] not in references or not any(site["uri"] == main_uri for site in references)):
            raise AssertionError(f"{workload.name}: navigation did not resolve to {edited_name} and its uses")
        return definition[0], {"definition": definition_timing, "references": references_timing}

    previous, opened = sample()
    edits = []
    for edit in range(1, repeated_edits + 2):
        server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": edited_uri, "version": edit + 1},
            "contentChanges": [{"text": "// Move the declaration in the editor.\n" * edit + original}],
        }})
        definition, timing = sample()
        old_line = previous["range"]["start"]["line"]
        if definition["range"]["start"]["line"] != old_line + 1:
            raise AssertionError(f"{workload.name}: edit {edit} did not move the definition one line")
        previous = definition
        edits.append(timing)
    return {"open": opened, "first_valid_edit": edits[0], "repeated_valid_edits": edits[1:]}


def markdown(projects):
    lines = [
        "| Project | Navigation stage | Request | Total ms | Workspace analysis calls / ms | Outside analysis calls / ms | Scan only ms | Lookup ms |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, project in projects.items():
        stages = [("Open", project["open"]), ("First valid edit", project["first_valid_edit"])]
        stages.extend((f"Later valid edit {i}", sample)
                      for i, sample in enumerate(project["repeated_valid_edits"], 1))
        for stage, sample in stages:
            for request, timing in sample.items():
                workspace = timing["analysis"]["workspace"]
                outside = timing["analysis"]["outside_workspace"]
                lines.append(
                    f"| {name} | {stage} | {request} | {timing['total_ms']:.3f} | "
                    f"{workspace['calls']} / {workspace['ms']:.3f} | "
                    f"{outside['calls']} / {outside['ms']:.3f} | "
                    f"{timing['workspace_scan_ms']:.3f} | {timing['lookup_ms']:.3f} |"
                )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    projects = {}
    with tempfile.TemporaryDirectory() as directory:
        for name, (edited, anchor) in PROJECTS.items():
            workload = Path(directory).resolve() / name
            shutil.copytree(ROOT / "applications" / name, workload)
            projects[name] = profile_project(workload, edited, anchor)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    report = {"format": "crank.lsp-navigation-profile.v1", "projects": projects}
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(markdown(projects))


if __name__ == "__main__":
    main()
