"""Mocked accounting for the instrumented formatter edit. No server runs."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import profile_lsp_cold as cold


class ColdChecks(unittest.TestCase):
    def test_nested_checks_are_charged_once_and_unchanged_dependencies_are_reported(self):
        root = Path("formatter")
        main, changed, reused = (root / name for name in ("main.crk", "options.crk", "other.crk"))
        store = SimpleNamespace(entry=main, modules={changed: SimpleNamespace(source="old")},
                                texts={changed: "new"}, done={main, changed, reused},
                                rechecked=[str(changed), str(main)])

        def check(instance, path):
            if path == main:
                cold.BufferStore._check(instance, changed)

        def run(instance):
            cold.BufferStore._start(instance)
            cold.BufferStore._check(instance, main)
            return "checked"

        with (patch.object(cold.BufferStore, "_check", check),
              patch.object(cold.BufferStore, "check_modules", run),
              patch.object(cold.BufferStore, "_start", lambda instance: None),
              patch.object(cold, "perf_counter_ns", side_effect=[x * 1000000 for x in (0, 3, 4, 6, 9, 14)]),
              cold.trace_checks(root) as stores):
            self.assertEqual(cold.BufferStore.check_modules(store), "checked")

        self.assertEqual(stores["main.crk"], {
            "discovery_ms": 3, "reused": ["other.crk"],
            "checks": [{"module": "main.crk", "reason": "cold", "ms": 7},
                       {"module": "options.crk", "reason": "source", "ms": 3, "caller": "main.crk"}]})

    def test_import_changes_are_distinct_from_dependency_invalidations(self):
        root = Path("formatter")
        known = SimpleNamespace(source="same", targets=("a",))
        first, second = root / "a.crk", root / "b.crk"
        store = SimpleNamespace(entry=first, modules={first: known, second: known},
                                texts={first: "same", second: "same"},
                                targets={first: (None, ("b",)), second: (None, ("a",))})
        with patch.object(cold.BufferStore, "_check", lambda *_: None), cold.trace_checks(root) as stores:
            for path in (first, second):
                cold.BufferStore._check(store, path)
        self.assertEqual([row["reason"] for row in stores["a.crk"]["checks"]], ["imports", "dependency"])

    def test_breakdown_preserves_edit_time_and_rejects_mixed_inputs(self):
        checks = [{"module": path, "reason": "cold", "ms": value}
                  for path, value in [("main.crk", 6), ("local.crk", 4), ("<compiler>/core/a.crk", 2)]]
        edit = {"entry_ms": {"main.crk": 20}, "total_ms": 25,
                "stores": {"main.crk": {"discovery_ms": 5, "checks": checks}}}
        query = {"analysis": {"outside_workspace": {"ms": 0}, "workspace": {"ms": 0}},
                 "module_analysis": {"ms": 0}, "workspace_scan_ms": 0, "lookup_ms": 0}
        profile = {"edit": edit, "definition": query, "references": query, "edit_kind": "literal"}
        rows = dict(cold.breakdown(profile))
        self.assertEqual(rows["Literal edit — main.crk — cold project imports"], 4)
        self.assertEqual(rows["Literal edit — main.crk — other"], 3)
        self.assertEqual(sum(rows.values()), 25)
        before = {"projects": {"formatter": {"cold_profile": dict(profile, edit_kind="comment")}}}
        after = {"projects": {"formatter": {"cold_profile": profile}}}
        with self.assertRaisesRegex(ValueError, "matching edit kinds"):
            list(cold.comparison(before, after))


class StdioTrace(unittest.TestCase):
    def test_wait_intersects_idle_collection_and_counts_repeated_checks(self):
        events = [
            ("edit", "handle", None, 0, 3),
            ("idle", "_idle", None, 3, 11),
            ("idle", "finish_analyses", None, 3, 6),
            ("idle", "_recheck", "main.crk", 3, 5),
            ("idle", "collect", None, 6, 11),
            ("definition", "handle", None, 12, 16),
            ("definition", "_recheck", "main.crk", 12, 14),
            ("definition", "_recheck", "main.crk", 14, 15),
        ]
        rows = [(phase, kind, path, start * 10**6, stop * 10**6)
                for phase, kind, path, start, stop in events]
        report = cold.stdio_report(rows, 7 * 10**6, 17 * 10**6)
        self.assertEqual(report["definition_ms"], 10)
        self.assertEqual(report["outside_handlers_and_idle_ms"], 2)
        idle = report["inclusive"]["idle"]
        self.assertEqual(idle["collect"], {"calls": 1, "ms": 5, "during_request_ms": 4})
        self.assertEqual(idle["finish_analyses"]["during_request_ms"], 0)
        self.assertEqual(report["inclusive"]["definition"]["_recheck"]["by_module"], {"main.crk": 2})
        with self.assertRaisesRegex(AssertionError, "one edit"):
            cold.stdio_report(rows[1:], 0, 100)

    def test_only_the_semantic_interval_is_traced_and_hooks_are_restored(self):
        from crank_lang.tooling import lsp_server
        from crank_lang.tooling.lsp_index import IndexStore

        root = Path("formatter")
        def handle(server, message):
            IndexStore._recheck(None, None, root / "main.crk", [], None)
            return "answer"

        with (patch.object(lsp_server.Server, "handle", handle),
              patch.object(IndexStore, "_recheck", return_value=None),
              patch.object(lsp_server, "_idle", lambda *_: lsp_server.gc.collect()),
              patch.object(lsp_server.gc, "collect", return_value=0)):
            for order in (cold.NAVIGATION, cold.NAVIGATION[::-1]):
                with cold.trace_stdio(root) as events:
                    for method in ("textDocument/didOpen", "textDocument/didChange", *order):
                        self.assertEqual(lsp_server.Server.handle(None, {"method": method}), "answer")
                        lsp_server._idle(None, None)
                self.assertIs(lsp_server.Server.handle, handle)
                first = order[0].split("/")[-1]
                self.assertEqual([row[:3] for row in events], [
                    ("edit", "_recheck", "main.crk"), ("edit", "handle", None),
                    ("idle", "collect", None), ("idle", "_idle", None),
                    (first, "_recheck", "main.crk"), (first, "handle", None)])

    def test_only_definition_opens_the_client_window(self):
        import json
        from tools.bench import benchmark_lsp

        def start(client, *, command, timeout):
            self.assertEqual(command[1:4], ["-m", "tools.bench.profile_lsp_cold", "formatter"])
            Path(command[-1]).write_text(json.dumps([
                ["edit", "handle", None, 0, 10], ["definition", "handle", None, 22, 38]]))

        def replay(*args, client_factory, references_first):
            self.assertFalse(references_first)
            client = client_factory(timeout=30)
            for method in ("initialize", *cold.NAVIGATION, "shutdown"):
                self.assertEqual(client.request(method, {}), "reply")

        with (patch.object(benchmark_lsp.Client, "__init__", start),
              patch.object(benchmark_lsp.Client, "request", return_value="reply"),
              patch.object(benchmark_lsp, "edit_before_navigation", replay),
              patch.object(cold, "perf_counter_ns", side_effect=[20, 40])):
            report = cold.profile_stdio(Path("formatter"), {}, {}, {}, "edit", {}, (), 30)
        self.assertEqual(report["definition_ms"], 20 / 1e6)

    def test_references_first_replay_checks_both_answers_and_charges_only_the_first(self):
        import json
        from tools.bench import benchmark_lsp

        definition, references = cold.NAVIGATION
        answers = {definition: ["target"], references: ["target", "call"]}
        events = [
            ("edit", "handle", None, 0, 10),
            ("edit", "_check", "options.crk", 2, 8),
            ("idle", "_idle", None, 10, 25),
            ("idle", "_recheck", "options.crk", 16, 23),
            ("references", "_workspace_analyses", None, 27, 38),
            ("references", "_importer_references", "main.crk", 28, 37),
            ("references", "_recheck", "main.crk", 29, 34),
            ("references", "handle", None, 26, 39),
        ]

        def start(client, *, command, timeout):
            Path(command[-1]).write_text(json.dumps(events))
            client.published = {}

        for mismatch in (None, definition, references):
            calls = []

            def request(client, method, params):
                calls.append(method)
                return {"result": [] if method == mismatch else answers[method]}

            with (patch.object(benchmark_lsp.Client, "__init__", start),
                  patch.object(benchmark_lsp.Client, "request", request),
                  patch.object(benchmark_lsp.Client, "close", return_value=0),
                  patch.object(benchmark_lsp.Client, "stop"),
                  patch.object(benchmark_lsp, "start_project", return_value={}),
                  patch.object(benchmark_lsp, "time_change", return_value=0.1),
                  patch.object(cold, "perf_counter_ns", side_effect=[20, 40])):
                args = (Path("formatter"), {}, {}, benchmark_lsp.open_document("import", "base"),
                        "changed", {}, ({}, answers), 30)
                if mismatch:
                    with self.assertRaisesRegex(AssertionError, mismatch + " differs"):
                        cold.profile_stdio(*args, references_first=True)
                    continue
                report = cold.profile_stdio(*args, references_first=True)
            self.assertEqual(calls, [references, definition])
            self.assertEqual(report["references_ms"], 20 / 1e6)
            self.assertEqual(report["inclusive"]["idle"]["_idle"]["during_request_ms"], 5 / 1e6)
            self.assertEqual(report["module_passes"], 3)
            self.assertEqual(report["repeat_passes"], 1)
            self.assertEqual(report["repeated_modules"], {"options.crk": 2})
            self.assertNotIn("definition", report["inclusive"])
        with self.assertRaisesRegex(AssertionError, "expected definition first"):
            cold.stdio_report(events, 20, 40)
