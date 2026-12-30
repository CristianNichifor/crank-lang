"""Check the retained memory comparison on a tiny workspace."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.bench.profile_lsp_reference_memory import _reopen, _verify_closed, compare, replay


class ReferenceMemoryTests(unittest.TestCase):
    def runs(self, importers=("extra",), *, reopens=0):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "main.crk").write_text(
                'import "project:worker"\nfn main() { print(worker.value()) }\n')
            (workspace / "worker.crk").write_text("pub fn value() -> i32 { return 7 }\n")
            for name in importers:
                (workspace / f"{name}.crk").write_text(
                    f'import "project:worker"\nfn {name}() -> i32 {{ return worker.value() }}\n')
            # Keep global tracing and whole-suite collection out of unit discovery.
            with (patch("tools.bench.profile_lsp_reference_memory.tracemalloc") as tracing,
                  patch("tools.bench.profile_lsp_reference_memory.gc")):
                tracing.get_traced_memory.return_value = (123, 456)
                if reopens:
                    # Six navigation stages, dependency close, three more closes, final close.
                    traced = [123] * 7 + [95, 110, 88, 20]
                    tracing.get_traced_memory.side_effect = [(live, 456) for live in traced * 2]
                return tuple(replay(workspace, "worker.crk", "worker.value(", mode, reopens=reopens)
                             for mode in (False, True))

    def test_repeated_dependency_close_and_final_close(self):
        disabled, enabled = self.runs(reopens=3)
        compare("toy", disabled, enabled)
        for run in (disabled, enabled):
            cycles = run["cycles"]
            self.assertEqual(cycles["after_close_bytes"], [95, 110, 88])
            self.assertEqual(cycles["last_minus_first_bytes"], -7)
            self.assertEqual(cycles["all_closed"]["bytes"], 20)
            self.assertEqual(cycles["all_closed"]["importers"], 0)

    def test_reopen_rejects_stale_location_or_missing_importer(self):
        opened = {"definition": {"locations": [1]}, "references": {"locations": [1, 2]}}
        server = Mock()
        server.reference_stores.held = {}
        server.locations.side_effect = [[1], [1], [1], [1, 2]]
        with self.assertRaisesRegex(ValueError, "references locations changed"):
            _reopen(server, "file:///test", "", opened, True)
        with self.assertRaisesRegex(AssertionError, "importer count"):
            _reopen(server, "file:///test", "", opened, True)

    def test_close_checks_open_entry_caches_without_finishing_analyses(self):
        server = Mock(documents={}, analyses={}, last_good={})
        server.reference_stores.held = {}
        server.stores.held = {}
        for entries in (server.stores.held, server.analyses, server.last_good):
            with patch.dict(entries, {"worker.crk": object()}):
                with self.assertRaisesRegex(AssertionError, "closed entry retained"):
                    _verify_closed(server, set())

    def test_compare_importer_lifetime_and_locations(self):
        disabled, enabled = self.runs()
        samples = compare("toy", disabled, enabled)
        self.assertEqual(list(samples["enabled"]),
                         ["open", "edit 1", "edit 2", "edit 3", "edit 4", "unchanged", "closed"])
        for label in ("open", "edit 1", "unchanged"):
            self.assertEqual(samples["disabled"][label]["ordinary_entries"], 1)
            self.assertEqual(samples["enabled"][label]["ordinary_entries"], 0)
            self.assertEqual(samples["enabled"][label]["importer"], "extra.crk")
        self.assertEqual(samples["enabled"]["closed"]["bytes"], 123)
        self.assertIsNone(samples["enabled"]["closed"]["importer"])
        with self.assertRaisesRegex(AssertionError, "open expected 1 retained"):
            compare("toy", disabled, disabled)
        enabled["profile"]["unchanged"]["references"]["locations"].pop()
        with self.assertRaisesRegex(ValueError, "references"):
            compare("toy", disabled, enabled)

    def test_second_importer_keeps_an_ordinary_entry_and_matching_locations(self):
        disabled, enabled = self.runs(("extra", "second"))
        samples = compare("toy", disabled, enabled)
        for label in ("open", "edit 1", "unchanged"):
            self.assertEqual(samples["disabled"][label]["ordinary_entries"], 2)
            self.assertEqual(samples["enabled"][label]["ordinary_entries"], 1)
            self.assertEqual(samples["enabled"][label]["importer"], "extra.crk")
        locations = enabled["profile"]["open"]["references"]["locations"]
        self.assertEqual({site["path"] for site in locations},
                         {"main.crk", "worker.crk", "extra.crk", "second.crk"})

    def test_reject_recreated_store_rescan_and_missing_eviction(self):
        disabled, enabled = self.runs()
        first = enabled["profile"]["first_valid_edit"]["references"]
        with patch.dict(first["retained"], store_turn=1):
            with self.assertRaisesRegex(AssertionError, "did not reuse"):
                compare("toy", disabled, enabled)
        with patch.dict(first["workspace_entries"], {"extra.crk": {"calls": 1}}):
            with self.assertRaisesRegex(AssertionError, "ordinary rescan"):
                compare("toy", disabled, enabled)
        with patch.dict(enabled["closed"], importers=1):
            with self.assertRaisesRegex(AssertionError, "closed expected 0 retained"):
                compare("toy", disabled, enabled)
