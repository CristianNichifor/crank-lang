"""Check the retained memory comparison on a tiny workspace."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench.profile_lsp_reference_memory import compare, replay


class ReferenceMemoryTests(unittest.TestCase):
    def runs(self, importers=("extra",)):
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
                return tuple(replay(workspace, "worker.crk", "worker.value(", mode)
                             for mode in (False, True))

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
