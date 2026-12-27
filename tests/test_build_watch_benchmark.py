"""Small input and validation fixtures for the native watch benchmark."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from tools.bench.benchmark_build_watch import Snapshot, check_parity, edit_source
from tools.bench.benchmark_scalability import generate_workload


class BuildWatchBenchmarkTests(unittest.TestCase):
    def test_edit_changes_only_one_worker_return(self):
        with tempfile.TemporaryDirectory() as directory:
            workload = generate_workload(Path(directory), lines=32, modules=2)
            original = workload.source.with_name("worker0.crk").read_text()
        edited = edit_source(original, 7)
        self.assertEqual(edited.replace("return total + 7", "return total"), original)
        self.assertNotEqual(edit_source(original, 8), edited)
        with self.assertRaisesRegex(ValueError, "one return"):
            edit_source("fn empty() {}\n", 7)

    def test_parity_rejects_bad_diagnostics_artifacts_and_execution(self):
        baseline = Snapshot({"unit worker": "unit"}, {"module.c": b"combined"}, (0, b"42\n", b""), "")
        check_parity(baseline, replace(baseline), b"42\n")
        for changed, error in (
            (replace(baseline, diagnostics="warning"), "diagnostics mismatch"),
            (replace(baseline, c_bundle={}), "c_bundle mismatch: unit worker"),
            (replace(baseline, artifacts={"module.c": b"other"}), "artifacts mismatch: module.c"),
            (replace(baseline, execution=(0, b"43\n", b"")), "incremental executable"),
            (replace(baseline, execution=(1, b"42\n", b"")), "incremental executable"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                check_parity(baseline, changed, b"42\n")


if __name__ == "__main__":
    unittest.main()
