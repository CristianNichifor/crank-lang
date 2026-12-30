"""Reporting should preserve the first edit and the order of later samples."""
import unittest
from unittest.mock import Mock, call, patch

from tools.bench.benchmark_lsp import (compare_first_edits, edit_before_navigation, open_document,
                                       time_project_open, timing_summary)


class EditorSampleTests(unittest.TestCase):
    def test_entry_and_import_split_a_single_open_interval(self):
        client = Mock()
        client.diagnostics_for.return_value = []
        entry, imported = open_document("file:///main.crk", ""), open_document("file:///lib.crk", "")
        with patch("tools.bench.benchmark_lsp.time.perf_counter", side_effect=[1, 1.1000004, 1.1250008]):
            result = time_project_open(client, entry, imported)
        self.assertEqual(client.mock_calls, [
            call.notify("textDocument/didOpen", entry), call.diagnostics_for("file:///main.crk"),
            call.notify("textDocument/didOpen", imported), call.diagnostics_for("file:///lib.crk")])
        # The total rounds once, independently of the two displayed intervals.
        self.assertEqual(result, {"open_entry_ms": 100, "open_import_ms": 25, "open_ms": 125.001})

    def test_clean_import_cannot_hide_entry_diagnostics(self):
        client = Mock()
        client.diagnostics_for.side_effect = [[{"message": "unexpected"}], []]
        with self.assertRaisesRegex(AssertionError, "unexpected open diagnostics"):
            time_project_open(client, open_document("file:///main.crk", ""), open_document("file:///lib.crk", ""))

    def cold_edit(self, *, mismatch=False, exit_code=0, intervals=(2, 2.01, 3, 3.04)):
        client = Mock(published={"import": ["unexpected"]} if mismatch == "diagnostics" else {})
        client.request.side_effect = [{}, {"result": [1]}, {"result": [2]}]
        client.diagnostics_for.return_value = []
        client.close.return_value = exit_code
        expected = ({}, {"textDocument/definition": [3 if mismatch == "definition" else 1],
                         "textDocument/references": [3 if mismatch == "references" else 2]})
        with patch("tools.bench.benchmark_lsp.Client", return_value=client) as factory, patch(
                "tools.bench.benchmark_lsp.time.perf_counter", side_effect=[0, .1, .14, 1, 1.03, *intervals]):
            try:
                result = edit_before_navigation({}, open_document("entry", ""), open_document("import", "base"),
                                                "moved", {}, expected, 15)
            finally:
                factory.assert_called_once_with(timeout=15)
                client.stop.assert_called_once()
        return result, client

    def test_first_edit_precedes_both_queries_and_waits_for_diagnostics(self):
        result, client = self.cold_edit()
        self.assertEqual(result["samples"], 1)
        self.assertEqual(result["navigation_order"], ["textDocument/definition", "textDocument/references"])
        self.assertEqual((result["open_ms"], result["edit_ms"], result["navigation_ms"]), (140, 30, 50))
        self.assertEqual((result["definition_ms"], result["references_ms"]), (10, 40))
        self.assertEqual(client.mock_calls, [
            call.request("initialize", {}), call.notify("initialized", {}),
            call.notify("textDocument/didOpen", open_document("entry", "")), call.diagnostics_for("entry"),
            call.notify("textDocument/didOpen", open_document("import", "base")), call.diagnostics_for("import"),
            call.notify("textDocument/didChange", {"textDocument": {"uri": "import", "version": 2},
                                                   "contentChanges": [{"text": "moved"}]}),
            call.diagnostics_for("import"), call.request("textDocument/definition", {}),
            call.request("textDocument/references", {}), call.close(), call.stop()])

    def test_split_navigation_rounds_the_combined_interval_only_once(self):
        result, _ = self.cold_edit(intervals=(2, 2.0100004, 3, 3.0400004))
        self.assertEqual((result["definition_ms"], result["references_ms"]), (10, 40))
        self.assertEqual(result["navigation_ms"], 50.001)

    def test_cold_edit_checks_answers_and_shutdown(self):
        for mismatch in ("definition", "references", "diagnostics"):
            with self.subTest(mismatch=mismatch), self.assertRaisesRegex(AssertionError, mismatch + " differ"):
                self.cold_edit(mismatch=mismatch)
        with self.assertRaisesRegex(AssertionError, "exited with 7"):
            self.cold_edit(exit_code=7)

    def test_semantic_edits_use_one_real_literal_and_a_fresh_oracle(self):
        from tools.bench import benchmark_lsp as bench

        self.assertEqual(bench.PROJECTS.keys(), bench.SEMANTIC_EDITS.keys())
        for project, (filename, _) in bench.PROJECTS.items():
            text = (bench.ROOT / "applications" / project / filename).read_text()
            original = open_document(filename, text)
            answers = ({}, {"locations": [1]})
            with (self.subTest(project=project),
                  patch.object(bench, "fresh_answers", return_value=answers) as fresh,
                  patch.object(bench, "edit_before_navigation") as measure):
                results = bench.semantic_edit(project, {}, "entry", original, "query", answers, 30)
                old, new = bench.SEMANTIC_EDITS[project]
                changed = text.replace(old, new)
                self.assertNotEqual(text, changed)
                self.assertEqual(len(text), len(changed))
                fresh.assert_called_once_with({}, ("entry", open_document(filename, changed)), "query")
                args = {}, "entry", original, changed, "query", answers, 30
                self.assertEqual(measure.call_args_list, [call(*args), call(*args, references_first=True, undo=True)])
                self.assertEqual(set(results), {"semantic_before_navigation", "semantic_references_first"})
                self.assertEqual(original["textDocument"]["text"], text)

    def test_semantic_probe_refuses_stale_anchors_and_changed_locations(self):
        from tools.bench import benchmark_lsp as bench

        old, _ = bench.SEMANTIC_EDITS["kv"]
        with (patch.object(bench, "fresh_answers", return_value=({}, {"locations": [2]})),
              patch.object(bench, "edit_before_navigation") as measure):
            for text in ("", old * 2):
                with self.assertRaisesRegex(ValueError, "anchor"):
                    bench.semantic_edit("kv", {}, {}, open_document("file", text), {}, ({}, {}), 30)
            with self.assertRaisesRegex(AssertionError, "changed diagnostics or navigation"):
                bench.semantic_edit("kv", {}, {}, open_document("file", old), {}, ({}, {"locations": [1]}), 30)
            measure.assert_not_called()

    def test_undo_rechecks_answers_and_includes_work_after_first_navigation(self):
        from tools.bench import benchmark_lsp as bench

        client = Mock(published={})
        client.diagnostics_for.return_value = []
        client.close.return_value = 0
        answers = dict(zip(bench.NAVIGATION, ([1], [2])))
        for mismatch in (False, True):
            client.request.side_effect = [{}, {"result": [2]}, {"result": [1]},
                                          {"result": [2]}, {"result": [7 if mismatch else 1]}]
            with patch.object(bench.time, "perf_counter", side_effect=range(15)):
                def run():
                    return edit_before_navigation({}, open_document("entry", ""),
                                                  open_document("import", "base"), "changed", {}, ({}, answers),
                                                  30, client_factory=lambda **kw: client,
                                                  references_first=True, undo=True)
                if mismatch:
                    with self.assertRaisesRegex(AssertionError, "undo.*differs"):
                        run()
                else:
                    session = run()
                    self.assertEqual((session["undo_edit_ms"], session["undo_navigation_ms"]), (1000, 2000))
                    client.notify.assert_called_with("textDocument/didChange", {
                        "textDocument": {"uri": "import", "version": 3}, "contentChanges": [{"text": "base"}]})
        project = dict(semantic_references_first=session, references_first_repeats=[
            dict(session, edit_ms=50, undo_edit_ms=300), dict(session, edit_ms=500, undo_edit_ms=20)])
        self.assertEqual(bench.navigation_and_undo("kv", project, 3), (300, 2000, 4520))
        self.assertEqual(bench.undo_coverage("kv", project, 3), (1, 1000))
        session["undo_edit_ms"] = 75
        self.assertEqual(bench.undo_coverage("kv", project, 3), (2, 300))
        session["undo_edit_ms"] = float("nan")
        with self.assertRaisesRegex(ValueError, "undo"):
            bench.undo_coverage("kv", project, 3)
        session["undo_edit_ms"] = 75
        del session["undo_navigation_ms"]
        with self.assertRaisesRegex(ValueError, "undo"):
            bench.navigation_and_undo("kv", project, 3)

    def test_first_navigation_target_counts_pairs_and_keeps_slow_outlier(self):
        from tools.bench import benchmark_lsp as bench

        def session(ms):
            return dict(open_ms=900, edit_ms=70, definition_ms=10, references_ms=ms - 10,
                        navigation_ms=ms, samples=1, navigation_order=list(bench.NAVIGATION[::-1]),
                        parity="passed", server_exit=0)

        project = dict(semantic_references_first=session(200),
                       references_first_repeats=[session(180), session(200.001)])
        self.assertEqual(bench.first_navigation_coverage("kv", project, 3), (2, 200.001))
        project["references_first_repeats"][1]["parity"] = "failed"
        with self.assertRaisesRegex(ValueError, "incomplete"):
            bench.first_navigation_coverage("kv", project, 3)

    def test_references_first_repeats_match_each_total_to_one_fresh_server(self):
        from tools.bench import benchmark_lsp as bench

        old, _ = bench.SEMANTIC_EDITS["kv"]
        answers = ({}, {})
        def session(opened, edit, query):
            return dict(open_ms=opened, edit_ms=edit, definition_ms=1, references_ms=query - 1,
                        navigation_ms=query, samples=1, navigation_order=list(bench.NAVIGATION[::-1]),
                        parity="passed", server_exit=0)

        runs = [session(50, 1, 2), session(1, 10, 2), session(1, 1, 100)]
        with (patch.object(bench, "fresh_answers", return_value=answers),
              patch.object(bench, "edit_before_navigation", side_effect=[{}, *runs]) as measure):
            project = bench.semantic_edit("kv", {}, {}, open_document("file", old), {}, answers, 30, rounds=3)
        self.assertEqual([c.kwargs for c in measure.call_args_list], [{}, *[{"references_first": True, "undo": True}] * 3])
        self.assertEqual(bench.references_first_medians("kv", project, 3), (1, 1, 1, 1, 2, 53))
        with self.assertRaisesRegex(ValueError, "expected 4"):
            bench.references_first_medians("kv", project, 4)
        for field, value in (("open_ms", -1), ("edit_ms", float("nan")), ("server_exit", 1),
                             ("navigation_order", list(bench.NAVIGATION)), ("parity", "failed")):
            with self.subTest(field=field), patch.dict(runs[-1], {field: value}), self.assertRaises(ValueError):
                bench.references_first_medians("kv", project, 3)

    def test_one_round_has_no_later_samples(self):
        report = timing_summary([0.125])
        self.assertEqual(report["first_ms"], 125.0)
        self.assertEqual(report["later"], {"samples": 0, "median_ms": None, "p95_ms": None})

    def test_navigation_keeps_the_cold_sample_out_of_later_percentiles(self):
        report = timing_summary([1.5, 0.03, 0.01, 0.02], series="requests_ms")
        self.assertEqual(report["requests_ms"], [1500.0, 30.0, 10.0, 20.0])
        self.assertEqual(report["p95_ms"], 1500.0)
        self.assertEqual(report["later"], {"samples": 3, "median_ms": 20.0, "p95_ms": 30.0})

    def test_comparison_combines_matching_rounds_before_taking_the_median(self):
        from tools.bench.benchmark_lsp import compare_projects, compare_startup

        project = dict(edited_file="lib.crk", parity="passed", server_exit=0, navigation={})
        for kind in ("valid", "invalid", "repair"):
            project[kind] = {"edits_ms": [500, 10, 20, 90]}
            project["navigation"][kind] = {"requests_ms": [600, 80, 10, 10]}
        report = {"rounds_per_project": 4, "projects": {"app": project}}
        rows = list(compare_projects(report, report))
        self.assertEqual([row[1] for row in rows], ["valid", "invalid", "repair"])
        self.assertEqual(rows[0][2:], ((500, 1100, 90), (500, 1100, 90)))
        project.update(open_ms=140, open_navigation_ms=60)
        # Saving 400 ms on first navigation costs 450 ms on open.
        moved = dict(project, open_navigation_ms=510, navigation=dict(
            project["navigation"], valid={"requests_ms": [200, 80, 10, 10]}))
        candidate = dict(report, projects={"app": moved})
        self.assertEqual(list(compare_startup(report, candidate)), [("app", (200, 1100, 1300), (650, 700, 1350))])
        project["before_navigation"] = self.cold_edit()[0]
        moved["before_navigation"] = dict(project["before_navigation"], edit_ms=10, navigation_ms=80)
        self.assertEqual(list(compare_first_edits(report, candidate)),
                         [("app", (500, 30, 140, 50, 220), (500, 10, 140, 80, 230))])
        project["semantic_before_navigation"] = dict(project["before_navigation"], edit_ms=110)
        moved["semantic_before_navigation"] = dict(moved["before_navigation"], edit_ms=70)
        self.assertEqual(list(compare_first_edits(report, candidate, semantic=True)),
                         [("app", (30, 110, 140, 50, 300), (10, 70, 140, 80, 290))])
        literal = moved["semantic_before_navigation"]
        literal.update(definition_ms=5, references_ms=74.999)
        self.assertEqual(list(compare_first_edits(report, candidate, semantic=True, split=True)),
                         [("app", (30, 110, 140, 10, 40, 50, 300), (10, 70, 140, 5, 74.999, 80, 290))])
        for item in (project, moved):
            capture = item["semantic_before_navigation"]
            item["semantic_references_first"] = dict(capture, navigation_order=capture["navigation_order"][::-1])
        reverse = dict(semantic=True, split=True, references_first=True)
        self.assertEqual(list(compare_first_edits(report, candidate, **reverse)),
                         list(compare_first_edits(report, candidate, semantic=True, split=True)))
        with patch.dict(moved["semantic_references_first"], navigation_order=literal["navigation_order"]):
            with self.assertRaisesRegex(ValueError, "navigation timings"):
                list(compare_first_edits(report, candidate, **reverse))
        with patch.dict(literal, navigation_order=list(reversed(literal["navigation_order"]))):
            with self.assertRaisesRegex(ValueError, "navigation timings"):
                list(compare_first_edits(report, candidate, semantic=True, split=True))
        for bad in (None, float("nan"), -1, 74):
            literal["references_ms"] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "navigation timings"):
                list(compare_first_edits(report, candidate, semantic=True, split=True))
        moved["semantic_before_navigation"]["server_exit"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete semantic edit"):
            list(compare_first_edits(report, candidate, semantic=True))
        moved["before_navigation"]["parity"] = "failed"
        with self.assertRaisesRegex(ValueError, "incomplete edit"):
            list(compare_first_edits(report, candidate))
        for change in (dict(server_exit=1), dict(parity="failed"), dict(edited_file="other.crk"),
                       dict(repair={"edits_ms": [1]})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                list(compare_projects(report, dict(report, projects={"app": dict(project, **change)})))


class ColdFormatterTests(unittest.TestCase):
    def replay(self, diagnostics, references):
        from pathlib import Path
        from tools.bench import profile_lsp_cold as cold

        root = Path("formatter")
        server = Mock()
        imported = open_document("file:///options.crk", "original")

        def change(method, params):
            self.assertEqual(method, "textDocument/didChange")
            self.assertEqual(params["contentChanges"], [{"text": "moved"}])
            server.measure.assert_not_called()
            for name in ("options.crk", "main.crk"):
                server._update_diagnostics(root / name, {})
            return {"total_ms": 8}

        server.notify.side_effect = change
        server.measure.side_effect = [([1], {"total_ms": 1}), (references, {"total_ms": 2})]
        with (patch.object(cold, "NavigationServer", return_value=server),
              patch.object(cold, "perf_counter_ns", side_effect=[0, 1000000, 2000000, 7000000]),
              patch.object(cold, "read_message", side_effect=[*diagnostics, None])):
            return cold.profile(root, {}, open_document("file:///main.crk", ""), imported, "moved", {},
                                ({}, dict(zip(cold.NAVIGATION, ([1], [1, 2])))))

    def test_edit_precedes_navigation_and_matches_fresh_answers(self):
        clean = [{"method": "textDocument/publishDiagnostics",
                  "params": {"uri": "file:///options.crk", "diagnostics": []}}]
        report = self.replay(clean, [1, 2])
        self.assertEqual(report["edit"]["entry_ms"], {"options.crk": 1, "main.crk": 5})
        self.assertEqual(report["references"]["total_ms"], 2)
        with self.assertRaisesRegex(AssertionError, "diagnostics differ"):
            self.replay([], [1, 2])
        with self.assertRaisesRegex(AssertionError, "references differs"):
            self.replay(clean, [1])

    def test_breakdown_preserves_totals_without_double_counting_nested_work(self):
        from tools.bench.profile_lsp_cold import comparison

        def replay(main):
            query = {"analysis": {"outside_workspace": {"ms": 10}, "workspace": {"ms": 20}},
                     "module_analysis": {"ms": 30, "phase_ms": {"check": 15}},
                     "workspace_scan_ms": 4, "lookup_ms": 5, "index_recheck_ms": 8}
            report = {"edit": {"total_ms": 11, "entry_ms": {"main.crk": main, "options.crk": 1}},
                      "definition": query, "references": query}
            return {"projects": {"formatter": {"cold_profile": report}}}

        rows = {k: (a, b) for k, a, b in comparison(replay(7), replay(5))}
        self.assertEqual(rows["Edit — other"], (3, 5))
        self.assertEqual(rows["References — importer store"], (30, 30))
        self.assertEqual(sum(a for a, _ in rows.values()), 11 + 2 * 69)
