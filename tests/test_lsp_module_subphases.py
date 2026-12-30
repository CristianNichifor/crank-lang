"""Mocked split of a cold didOpen's module checks by module and subphase. No server runs."""
from itertools import count
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_unit
from crank_lang.tooling import lsp_server
from tools.bench import profile_lsp_cold as cold

ROOT = Path.cwd() / "formatter"
OPEN = {"method": "textDocument/didOpen",
        "params": {"textDocument": {"uri": lsp_server.uri_from_path(ROOT / "main.crk")}}}


class CheckProfile(unittest.TestCase):
    def trace(self, messages=(OPEN,), failing=None):
        """main.crk checks options.crk while it loads its imports. Every clock reading takes 1 ms."""
        clock = count(0, 10**6)

        def handle(server, message):
            try: cold.BufferStore._check(None, ROOT / "main.crk")
            except RuntimeError: pass
            return "answer"

        def idle(server, inbox):
            # A subphase outside a module check, such as the index lowering a unit.
            cold.BufferStore._parse(None, ROOT / "main.crk")
            if not failing: module_unit._lower_owned_fresh(None)

        def check(store, path):
            cold.BufferStore._parse(store, path)
            module_unit.ModuleUnit.discover(None, path)
            module_unit._lower_owned_fresh(None, _observe=None)

        def discover(unit, path):
            if path.name == "main.crk": cold.BufferStore._check(None, ROOT / "options.crk")

        def lower(checker, _observe=None):
            if failing: raise RuntimeError(failing)

        with (patch.object(lsp_server.Server, "handle", handle), patch.object(lsp_server, "_idle", idle),
              patch.object(cold.BufferStore, "_check", check),
              patch.object(cold.BufferStore, "_parse", lambda *_: None),
              patch.object(module_unit.ModuleUnit, "discover", discover),
              patch.object(module_unit, "_lower_owned_fresh", lower),
              patch.object(cold, "perf_counter_ns", side_effect=clock)):
            with cold.trace_opens(ROOT) as opens:
                for message in messages:
                    self.assertEqual(lsp_server.Server.handle(None, message), "answer")
                    lsp_server._idle(None, None)
            self.assertIs(cold.BufferStore._check, check)
            self.assertIs(module_unit.ModuleUnit.discover, discover)
            self.assertIs(module_unit._lower_owned_fresh, lower)
        return opens, next(clock) // 10**6

    def test_modules_and_subphases_are_exclusive(self):
        (row,), readings = self.trace()
        self.assertEqual(readings, 20)
        # The nested check costs 7 ms, which neither main.crk nor its load subphase is charged.
        self.assertEqual(row["notification"], {"total_ms": 17, "phases": {
            "module checks": {"BufferStore._check": {"calls": 2, "ms": 15}},
            "other": {"Server.handle": {"calls": 1, "ms": 2}}}})
        self.assertEqual(row["checks"], {"notification": {
            "calls": 2, "ms": 15, "subphases": {"parse": 2, "load": 3, "lower": 2, "other": 8},
            "modules": {
                "main.crk": {"calls": 1, "ms": 8, "subphases": {"parse": 1, "load": 2, "lower": 1, "other": 4}},
                "options.crk": {"calls": 1, "ms": 7, "subphases": {"parse": 1, "load": 1, "lower": 1, "other": 4}}}}})

    def test_a_subphase_outside_a_module_check_reads_no_clock(self):
        (row,), readings = self.trace((OPEN, {"method": "textDocument/didChange"}))
        # The idle pass after the opening reads the clock twice, and the edit never.
        self.assertEqual(row["idle"], {"total_ms": 1, "phases": {"other": {"_idle": {"calls": 1, "ms": 1}}}})
        self.assertNotIn("idle", row["checks"])
        self.assertEqual(readings, 20)

    def test_a_failed_check_keeps_the_sums(self):
        opens, _ = self.trace((OPEN, OPEN), failing="lowering")
        self.assertEqual(len(opens), 2)
        for row in opens:
            found = row["checks"]["notification"]
            self.assertEqual(found["calls"], 2)
            self.assertEqual(found["ms"], row["notification"]["phases"]["module checks"]["BufferStore._check"]["ms"])
            self.assertEqual(sum(found["subphases"].values()), found["ms"])
            self.assertEqual(sum(module["ms"] for module in found["modules"].values()), found["ms"])
            for module in found["modules"].values():
                self.assertEqual(sum(module["subphases"].values()), module["ms"])
        self.assertEqual(opens[0]["checks"], opens[1]["checks"])

    def test_the_rows_explain_a_breakdown_row_without_changing_it(self):
        query = {"analysis": {"outside_workspace": {"ms": 0}, "workspace": {"ms": 0}},
                 "module_analysis": {"ms": 0}, "workspace_scan_ms": 0, "lookup_ms": 0}
        opens, _ = self.trace()
        report = {"edit": {"entry_ms": {}, "total_ms": 0}, "definition": query, "references": query,
                  "stdio": {"opens": opens}}
        label = "Open 1 (stdio) — main.crk — notification — module checks"
        rows = list(cold.check_breakdown(report))
        self.assertEqual(rows, [
            (f"{label} — subphase other", 8), (f"{label} — subphase load", 3),
            (f"{label} — subphase parse", 2), (f"{label} — subphase lower", 2),
            (f"{label} — module main.crk", 8), (f"{label} — module options.crk", 7)])
        whole = dict(cold.breakdown(report))
        self.assertEqual(whole[label], 15)
        self.assertEqual(sum(whole.values()), 17 + 1)
        self.assertEqual(list(cold.check_breakdown({"stdio": {"opens": [{"document": "main.crk"}]}})), [])

    def test_every_subphase_names_a_function_of_the_compiler(self):
        hooks = cold._check_subphases()
        self.assertEqual(len({label for label, _, _ in hooks}), len(hooks))
        self.assertNotIn("other", [label for label, _, _ in hooks])
        for label, owner, name in hooks:
            self.assertTrue(callable(getattr(owner, name, None)), f"{label}: {name}")


if __name__ == "__main__":
    unittest.main()
