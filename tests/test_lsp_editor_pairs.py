"""Interleaved editor comparisons and isolated opening attribution, without starting servers."""
from contextlib import redirect_stdout
from io import StringIO
from itertools import count, permutations
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Checker
from crank_lang.incremental.module_unit import ModuleUnit
from crank_lang.tooling import lsp_server
from tools.bench import editor_pairs as pairs, profile_lsp_cold as cold


def sample(opened=500, edit=40):
    return dict(parity="passed", server_exit=0, samples=1, open_ms=opened, open_entry_ms=opened - 10,
                open_import_ms=10, edit_ms=edit, navigation_order=list(pairs.bench.NAVIGATION[::-1]),
                definition_ms=10, references_ms=190, navigation_ms=200, undo_edit_ms=75, undo_navigation_ms=20)


class EditorPairs(unittest.TestCase):
    def test_positions_and_predecessors(self):
        for size in (0, 1, 4):
            with self.assertRaises(ValueError): pairs.orders(size)
        self.assertEqual(set(pairs.orders(6)), set(permutations(pairs.ARMS)))
        for position in zip(*pairs.orders(3)):
            self.assertEqual(set(position), set(pairs.ARMS))

    def test_medians_pair_before_aggregating_and_keep_target_edges(self):
        rows = []
        for order, base, candidate, edit in zip(pairs.orders(3), (100, 500, 300), (400, 500, 600), (200, 200, 10)):
            data = dict(base=sample(base), candidate=sample(candidate, edit), control=sample(600))
            rows.append({arm: data[arm] for arm in order})
        result = pairs.summarize(rows)
        self.assertEqual(result["open_ms"]["candidate_over_base"], 2)
        self.assertEqual(result["open_ms"]["control_over_candidate_range"], [1, 1.5])
        self.assertEqual(result["open_ms"]["within_target"], dict(base=3, candidate=2, control=0))
        self.assertEqual(result["navigation_ms"]["within_target"]["control"], 3)
        self.assertEqual(result["undo_edit_ms"]["within_target"]["base"], 3)
        self.assertEqual(result["through_first_navigation_ms"]["median_ms"]["candidate"], 810)

    def test_missing_or_corrupt_control_cannot_pass(self):
        for change in (None, dict(parity="failed"), dict(server_exit=1), dict(open_entry_ms=42),
                       dict(undo_edit_ms=float("nan")), dict(open_import_ms=0)):
            rows = [{arm: sample() for arm in order} for order in pairs.orders(3)]
            if change is None: del rows[1]["control"]
            else: rows[1]["control"].update(change)
            with self.assertRaises(ValueError): pairs.summarize(rows)

    def test_sessions_bind_both_command_and_cwd_to_selected_compiler(self):
        tree = Path.cwd() / "other"
        with patch.object(pairs.bench, "Client") as client, patch.object(pairs.bench, "edit_before_navigation") as run:
            pairs.session(tree, ())
            options = run.call_args.kwargs
            self.assertTrue(options["references_first"] and options["undo"])
            options["client_factory"](timeout=60)
            client.assert_called_once_with(cwd=tree, command=[pairs.sys.executable, str(tree / "crank"), "lsp"], timeout=60)

    def test_oracle_rejects_changed_answers_and_empty_references(self):
        project = pairs.bench.ROOT / "applications" / "formatter"
        definition = {"uri": (project / "options.crk").as_uri()}
        use = {"uri": (project / "main.crk").as_uri()}
        valid = dict(zip(pairs.bench.NAVIGATION, ([definition], [definition, use])))
        empty = dict.fromkeys(pairs.bench.NAVIGATION, [])
        for before, after in ((valid, empty), (empty, empty)):
            with patch.object(pairs.bench, "fresh_answers", side_effect=[({}, before), ({}, after)]):
                with self.assertRaises(AssertionError): pairs.oracle(project)

    def test_control_repeats_candidate_in_independent_sessions_using_one_project(self):
        target = pairs.bench.ROOT
        base = target / "base"
        with (patch.dict(pairs.bench.PROJECTS, {"formatter": ("options.crk", "options.parse(")}, clear=True),
              patch.object(pairs.shutil, "copytree"), patch.object(pairs, "oracle", return_value=("shared",)) as oracle,
              patch.object(pairs.subprocess, "check_output", side_effect=["old", "new", "new"]),
              patch.object(pairs, "session", side_effect=lambda *_: sample()) as sessions):
            result = pairs.compare(base, target, 6)
        oracle.assert_called_once()
        trees = [base if arm == "base" else target for order in pairs.orders(6) for arm in order]
        self.assertEqual([call.args for call in sessions.call_args_list], [(tree, ("shared",)) for tree in trees])
        self.assertEqual(result["commits"], dict(base="old", candidate="new", control="new"))
        with redirect_stdout(StringIO()) as output:
            pairs.report(result)
        self.assertIn("≤500 ms · 6/6/6", output.getvalue())


class OpeningStages(unittest.TestCase):
    def test_outer_block_costs_belong_to_each_consumer_and_phase(self):
        root = Path.cwd() / "project"
        message = {"method": "textDocument/didOpen", "params": {"textDocument": {"uri": (root / "main.crk").as_uri()}}}
        token = SimpleNamespace(file=str(root / "shared.crk"), line=4, col=7)
        checker = SimpleNamespace(current=SimpleNamespace(children=[1], token=token))

        def handle(server, request):
            for name in ("main.crk", "second.crk"):
                cold.BufferStore._check(None, root / name)

        def check(store, path):
            ModuleUnit.discover(None, path)
            ModuleUnit.check(None, None)
            unit._lower_owned_fresh(None)

        def discover(loader, path):
            ModuleUnit._reached(None, [])
            ModuleUnit._take_imports(None, set())

        def block(owner, body):
            if body: Checker.block(owner, [])

        def inspect(*args):
            Checker.block(checker, checker.current.children)

        from crank_lang.incremental import module_unit as unit
        with (patch.object(lsp_server.Server, "handle", handle), patch.object(cold.BufferStore, "_check", check),
              patch.object(ModuleUnit, "discover", discover), patch.object(ModuleUnit, "_reached", lambda *_: None),
              patch.object(ModuleUnit, "_take_imports", lambda *_: None), patch.object(Checker, "block", block),
              patch.object(ModuleUnit, "check", inspect), patch.object(unit, "_lower_owned_fresh", inspect),
              patch.object(cold, "perf_counter_ns", side_effect=count(0, 10**6))):
            with cold.trace_opens(root) as opens:
                lsp_server.Server.handle(None, message)
            self.assertIs(Checker.block, block)
        checks = opens[0]["notification"]["body_checks"]
        details = opens[0]["checks"]["notification"]["details"]
        self.assertEqual(details["load"]["declaration reach"], 2)
        self.assertEqual(details["load"]["import copies"], 2)
        for stage in ("check", "lower"):
            self.assertEqual(details[stage]["function blocks"], 2)
            self.assertEqual(checks[stage]["shared.crk:4:7"],
                             {name: {"calls": 1, "ms": 1} for name in ("main.crk", "second.crk")})
