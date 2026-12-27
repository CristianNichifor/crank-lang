"""Check the retained memory comparison on a tiny workspace."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench.profile_lsp_reference_memory import compare, replay


class ReferenceMemoryTests(unittest.TestCase):
    def test_compare_importer_lifetime_and_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "main.crk").write_text(
                'import "project:worker"\nfn main() { print(worker.value()) }\n')
            (workspace / "worker.crk").write_text("pub fn value() -> i32 { return 7 }\n")
            (workspace / "extra.crk").write_text(
                'import "project:worker"\nfn extra() -> i32 { return worker.value() }\n')
            # Keep global tracing and whole-suite collection out of unit discovery.
            with (patch("tools.bench.profile_lsp_reference_memory.tracemalloc") as tracing,
                  patch("tools.bench.profile_lsp_reference_memory.gc")):
                tracing.get_traced_memory.return_value = (123, 456)
                disabled, enabled = (replay(workspace, "worker.crk", "worker.value(", mode)
                                     for mode in (False, True))

        samples = compare("toy", disabled, enabled)
        self.assertEqual(list(samples["enabled"]),
                         ["open", "edit 1", "edit 2", "edit 3", "edit 4", "unchanged", "closed"])
        self.assertEqual(samples["disabled"]["edit 1"]["ordinary_entries"], 1)
        self.assertEqual(samples["enabled"]["edit 1"]["ordinary_entries"], 0)
        self.assertEqual(samples["enabled"]["closed"]["bytes"], 123)
        with self.assertRaisesRegex(AssertionError, "expected 1 retained"):
            compare("toy", disabled, disabled)
        enabled["profile"]["unchanged"]["references"]["locations"].pop()
        with self.assertRaisesRegex(ValueError, "references"):
            compare("toy", disabled, enabled)
