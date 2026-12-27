"""Exercise the navigation timing breakdown on a small in-process workspace."""
from pathlib import Path
import tempfile
import unittest

from tools.bench.profile_lsp_navigation import markdown, profile_project


class NavigationProfileTests(unittest.TestCase):
    def test_profiles_open_and_moving_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "main.crk").write_text(
                "import \"project:worker\"\nfn main() { print(worker.value()) }\n")
            (workspace / "worker.crk").write_text("pub fn value() -> i32 { return 7 }\n")
            (workspace / "extra.crk").write_text(
                "import \"project:worker\"\nfn extra() -> i32 { return worker.value() }\n")
            report = profile_project(workspace, "worker.crk", "worker.value(", repeated_edits=2)

        self.assertEqual(len(report["repeated_valid_edits"]), 2)
        for stage in (report["open"], report["first_valid_edit"], *report["repeated_valid_edits"]):
            self.assertEqual(set(stage), {"definition", "references"})
            definition = stage["definition"]
            self.assertEqual(definition["analysis"]["workspace"], {"calls": 0, "ms": 0})
            self.assertEqual(definition["workspace_scan_ms"], 0)
            references = stage["references"]
            self.assertGreater(references["analysis"]["workspace"]["calls"], 0)
            for timing in stage.values():
                times = [timing["workspace_scan_ms"], timing["lookup_ms"],
                         *(scope["ms"] for scope in timing["analysis"].values())]
                self.assertTrue(all(time >= 0 for time in times))
                self.assertAlmostEqual(timing["total_ms"], sum(times))

        table = markdown({"toy": report})
        self.assertIn("| toy | First valid edit | references |", table)
        self.assertIn("| toy | Later valid edit 2 | definition |", table)
