"""Check the frozen starters and answer key. These checks do not score readers."""
from contextlib import chdir
import csv
from pathlib import Path
import runpy
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, error_messages
from crank_lang.interpreter.runtime import Interpreter, Result
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/readability"
CORPUS = runpy.run_path(str(FIXTURES / "prepare.py"))
PAIRS = CORPUS["PAIRS"]
prepare = CORPUS["prepare"]


class ReadabilityTests(unittest.TestCase):
    def test_sheets_cover_every_task_without_answers(self):
        self.assertEqual(set(PAIRS), {"parsing", "borrowing", "output", "cleanup", "paired", "ownership"})
        tasks = [topic + "-" + mode for topic in PAIRS for mode in ("edit", "repair")]
        for kind in ("human", "agent"):
            with (FIXTURES / f"{kind}.csv").open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertCountEqual([row.pop("task") for row in rows], tasks)
            self.assertTrue(all(value == "" for row in rows for value in row.values()))

    def test_broken_starters_report_the_expected_first_diagnostic(self):
        for topic, pair in PAIRS.items():
            with self.subTest(topic=topic), tempfile.TemporaryDirectory() as work:
                folder = Path(work) / "starter"
                prepare(topic + "-repair", folder, "trial_cedar")
                self.assertEqual({p.name for p in folder.iterdir()},
                                 {"main.crk", "prompt.txt", *pair.get("support", [])})
                path = folder / "main.crk"
                self.assertIn("trial_cedar", path.read_text(encoding="utf-8"))
                with self.assertRaises(Fault) as caught:
                    checked(path)
                self.assertEqual(caught.exception.diagnostic.code, pair["diagnostic"])

    def test_starters_and_reference_edits(self):
        for topic, pair in PAIRS.items():
            with self.subTest(topic=topic), tempfile.TemporaryDirectory() as work:
                folder = Path(work) / "starter"
                prepare(topic + "-edit", folder)
                path = folder / "main.crk"
                source = path.read_text(encoding="utf-8")
                self.assertEqual(source.count(pair["original"]), 1)
                for text in (source, source.replace(pair["original"], pair["example"])):
                    path.write_text(text, encoding="utf-8")
                    program = checked(path)
                    # The foreign handle requires a native C runtime.
                    if topic != "ownership":
                        for case in pair["cases"]:
                            self.assert_case(program, case)

    def assert_case(self, program, case):
        output = bytearray()

        def write(data):
            if case.get("reject_write"):
                raise OSError("closed")
            output.extend(data)

        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            for name, contents in case.get("files", {}).items():
                Path(name).write_bytes(contents.encode())
            result = Interpreter(program, lambda line: write((line + "\n").encode()), byte_writer=write).run()
        self.assertEqual(output, case["stdout"].encode())
        if isinstance(result, Result) and result.error is not None:
            messages = error_messages(program.records, program.functions["main"].attrs["return"])
            self.assertEqual(messages[result.error.tag - 1], case["error"])
        else:
            self.assertEqual(result if isinstance(result, int) else 0, case["status"])
