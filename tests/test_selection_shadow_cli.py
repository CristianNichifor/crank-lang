"""A prediction must not change actual test execution or replace user files."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest

import crank


class SelectionCLI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / "main.crk"
        self.source.write_bytes(Path(__file__).with_name("pass").joinpath("shift-width.crk").read_bytes())
        self.report = self.source.with_suffix(".json")

    def invoke(self, report, *options):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status = crank.main(["test", str(self.source), "--json", "--selection-shadow", str(report), *options])
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertEqual(status, 0 if result["ok"] else 1)
        return result

    def test_warm_prediction_still_executes_the_test(self):
        for cold in (True, False):
            result = self.invoke(self.report)
            self.assertTrue(result["ok"], result)
            self.assertIn("PASS shift counts below the operand width", result["output"])
            data = json.loads(self.report.read_text())
            self.assertEqual(len(data["executed"]), 1)
            self.assertEqual(data["selected"], data["executed"] if cold else [])
            self.assertEqual(data["missed_failures"], [])

    def test_never_replace_a_source_or_unrelated_file(self):
        self.report.write_text('{"keep": 42}')
        for path in (self.source, self.report):
            before = path.read_bytes()
            self.assertFalse(self.invoke(path)["ok"])
            self.assertEqual(path.read_bytes(), before)

    def test_conflicting_modes_do_not_write_a_report(self):
        for options in (["--filter", ""], ["--backend", "all"], ["--docs"], ["--coverage"], ["--native-coverage"]):
            with self.subTest(options=options), self.assertRaises(SystemExit) as stopped:
                self.invoke(self.report, *options)
            self.assertEqual(stopped.exception.code, 2)
            self.assertFalse(self.report.exists())
