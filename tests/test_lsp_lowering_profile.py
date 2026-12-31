"""Mocked split of the lower and check subphases of a module check by their parts. No server runs."""
from itertools import count
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.frontend import traits
from crank_lang.frontend.generic_data import GenericData
from crank_lang.incremental import module_unit
from crank_lang.support import compiler_profile
from crank_lang.tooling import lsp_server
from tools.bench import profile_lsp_cold as cold

ROOT = Path.cwd() / "formatter"
OPEN = {"method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": lsp_server.uri_from_path(ROOT / "main.crk")}}}
LOWER = {"ownership": 1, "liveness": 2, "origins": 1, "other": 3}
CHECK = {"checking": 2, "traits": 1, "other": 2}


class PartProfile(unittest.TestCase):
    def trace(self):
        """One module check that checks, then lowers. Every clock reading takes 1 ms."""
        clock = count(0, 10**6)
        marks, run = compiler_profile.phase, GenericData.run

        def handle(server, message):
            cold.BufferStore._check(None, ROOT / "main.crk")

        def idle(server, inbox):
            # Lowering outside a module check, such as the index lowering a unit.
            module_unit._lower_owned_fresh(None)
            traits.index(None)

        def check(store, path):
            module_unit.ModuleUnit.check(None, None)
            module_unit._lower_owned_fresh(None)

        def inspect(unit, program):
            with compiler_profile.phase("checking"):
                traits.index(None)

        def lower(checker, _observe=None):
            with compiler_profile.phase("lower"):
                with compiler_profile.phase("ownership"):
                    traits.index(None)  # a part of check, so not one of lower
                with compiler_profile.phase("liveness"):
                    with compiler_profile.phase("origins"): pass

        def index(checker): pass

        with (patch.object(lsp_server.Server, "handle", handle), patch.object(lsp_server, "_idle", idle),
              patch.object(cold.BufferStore, "_check", check),
              patch.object(module_unit.ModuleUnit, "check", inspect),
              patch.object(module_unit, "_lower_owned_fresh", lower),
              patch.object(traits, "index", index),
              patch.object(cold, "perf_counter_ns", side_effect=clock)):
            with cold.trace_opens(ROOT) as opens:
                lsp_server.Server.handle(None, OPEN)
                handled = next(clock) // 10**6
                lsp_server._idle(None, None)
            # Every hook is gone, also the one on the phase marks of the compiler.
            self.assertIs(compiler_profile.phase, marks)
            self.assertIs(traits.index, index)
            self.assertIs(GenericData.run, run)
            self.assertIs(module_unit._lower_owned_fresh, lower)
            self.assertIs(module_unit.ModuleUnit.check, inspect)
        return opens, handled, next(clock) // 10**6

    def test_parts_are_exclusive_and_keep_the_total_of_their_subphase(self):
        (row,), handled, readings = self.trace()
        self.assertEqual(handled, 18)
        self.assertEqual(row["notification"], {"total_ms": 17, "phases": {
            "module checks": {"BufferStore._check": {"calls": 1, "ms": 15}},
            "other": {"Server.handle": {"calls": 1, "ms": 2}}}})
        found = row["checks"]["notification"]
        # lower took 7 ms and check 5 ms before either was split.
        whole = {"calls": 1, "ms": 15, "subphases": {"check": 5, "lower": 7, "other": 3},
                 "details": {"check": CHECK, "lower": LOWER}}
        self.assertEqual(found, {**whole, "modules": {"main.crk": whole}})
        self.assertEqual(sum(found["subphases"].values()), found["ms"])
        for label, parts in found["details"].items():
            self.assertEqual(sum(parts.values()), found["subphases"][label])

    def test_partial_marks_include_unmarked_calls_in_other(self):
        def handle(server, message):
            for marked in (False, True, False):
                cold.BufferStore._check(None, ROOT / "main.crk", marked)

        def check(store, path, marked):
            module_unit._lower_owned_fresh(marked)

        def lower(marked):
            if marked:
                with compiler_profile.phase("ownership"): pass

        with (patch.object(lsp_server.Server, "handle", handle),
              patch.object(cold.BufferStore, "_check", check),
              patch.object(module_unit, "_lower_owned_fresh", lower),
              patch.object(cold, "perf_counter_ns", side_effect=count(0, 10**6)),
              cold.trace_opens(ROOT) as opens):
            lsp_server.Server.handle(None, OPEN)
        found = opens[0]["checks"]["notification"]
        for row in (found, found["modules"]["main.crk"]):
            self.assertEqual(row["subphases"]["lower"], 5)
            self.assertEqual(row["details"]["lower"], {"ownership": 1, "other": 4})

    def test_a_part_outside_a_module_check_reads_no_clock(self):
        (row,), handled, readings = self.trace()
        # The idle pass reads the clock twice, its lowering and its phase marks never.
        self.assertEqual(readings - handled, 1 + 2)
        self.assertEqual(row["idle"], {"total_ms": 1, "phases": {"other": {"_idle": {"calls": 1, "ms": 1}}}})
        self.assertNotIn("idle", row["checks"])

    def test_the_parts_follow_the_rows_they_explain(self):
        opens, _, _ = self.trace()
        label = "Open 1 (stdio) — main.crk — notification — module checks"
        rows = list(cold.check_breakdown({"stdio": {"opens": opens}}))
        self.assertEqual(rows[:4], [
            (f"{label} — subphase lower", 7), (f"{label} — subphase check", 5),
            (f"{label} — subphase other", 3), (f"{label} — module main.crk", 15)])
        self.assertEqual(rows[4:], [
            (f"{label} — subphase check — checking", 2), (f"{label} — subphase check — other", 2),
            (f"{label} — subphase check — traits", 1),
            (f"{label} — subphase lower — other", 3), (f"{label} — subphase lower — liveness", 2),
            (f"{label} — subphase lower — ownership", 1), (f"{label} — subphase lower — origins", 1)])

    def test_graph_coverage_counts_bodies_including_empty_edge_sets(self):
        from types import SimpleNamespace
        from crank_lang.semantics import self_recursion
        functions = {"main": None, "leaf": None}
        edges = {"leaf": set()}

        def handle(server, message):
            cold.BufferStore._check(None, ROOT / "main.crk")

        def lower(checker):
            self_recursion.mutual_recursion(functions, settled_calls=edges)
            module_unit.CheckedModule._observe(None, SimpleNamespace(
                functions=functions, _summary_callees=edges), None, None)
            # The same profiler also runs on a base compiler without either capture.
            self_recursion.mutual_recursion(functions)
            module_unit.CheckedModule._observe(None, SimpleNamespace(functions=functions), None, None)

        with (patch.object(lsp_server.Server, "handle", handle),
              patch.object(cold.BufferStore, "_check", lambda *_: module_unit._lower_owned_fresh(None)),
              patch.object(module_unit, "_lower_owned_fresh", lower),
              patch.object(self_recursion, "mutual_recursion", lambda *a, **k: None),
              patch.object(module_unit.CheckedModule, "_observe", lambda *a: None)):
            with cold.trace_opens(ROOT) as opens:
                lsp_server.Server.handle(None, OPEN)
        self.assertEqual(opens[0]["notification"]["call_graphs"], {
            "recursion": {"bodies": 4, "captured": 1}, "runtime": {"bodies": 4, "captured": 1}})

    def test_fixed_points_belong_to_the_innermost_checked_module(self):
        from types import SimpleNamespace
        from crank_lang.semantics.arena_provenance import ArenaProvenance

        def handle(server, message):
            cold.BufferStore._check(None, ROOT / "main.crk")

        def check(store, path):
            if path.name == "main.crk":
                cold.BufferStore._check(None, ROOT / "child.crk")
            work = SimpleNamespace(function_runs=1, passes=3, replays=2,
                                   ir=SimpleNamespace(analysis_stats={}))
            for _ in range(2 if path.name == "main.crk" else 1):
                ArenaProvenance.converge(work)

        def converge(work):
            work.function_runs += 2
            work.passes += 5
            work.replays += 3
            work.ir.analysis_stats["owner_summary_updates"] = 1

        with (patch.object(lsp_server.Server, "handle", handle),
              patch.object(cold.BufferStore, "_check", check),
              patch.object(ArenaProvenance, "converge", converge)):
            with cold.trace_opens(ROOT) as opens:
                lsp_server.Server.handle(None, OPEN)
            self.assertIs(ArenaProvenance.converge, converge)
        self.assertEqual(opens[0]["notification"]["arena_work"], {
            "child.crk": {"fixed_points": 1, "function_runs": 2, "passes": 5, "comparisons": 3, "summary_updates": 1},
            "main.crk": {"fixed_points": 2, "function_runs": 4, "passes": 10, "comparisons": 6, "summary_updates": 2}})

    def test_a_revision_without_a_part_is_traced_without_it(self):
        for label, part, owner, name in cold._check_details():
            self.assertTrue(callable(getattr(owner, name)), f"{label}: {part}")
        self.assertEqual({label for label, *_ in cold._check_details()} - {label for label, *_ in cold._check_subphases()},
                         set())
        missing = (("check", "gone", "crank_lang.frontend.no_such_module", "run"),
                   ("check", "renamed", "crank_lang.frontend.traits", "no_such_function"),
                   ("check", "moved", "crank_lang.frontend.generic_data", "NoSuchClass.run"))
        with patch.object(cold, "_DETAILS", missing):
            self.assertEqual(cold._check_details(), ())
            (row,), _, _ = self.trace()
        self.assertEqual(row["checks"]["notification"]["details"],
                         {"check": {"checking": 1, "other": 2}, "lower": LOWER})


if __name__ == "__main__":
    unittest.main()
