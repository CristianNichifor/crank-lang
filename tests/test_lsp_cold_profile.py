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
