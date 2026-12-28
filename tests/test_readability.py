"""Check the frozen starters and answer key. These checks do not score readers."""
from contextlib import chdir
import csv
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, error_messages
from crank_lang.interpreter.runtime import Interpreter, Result
from tests.test_c_exports import PIC, PROGRAM_EXE
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/readability"
CORPUS = runpy.run_path(str(FIXTURES / "prepare.py"))
PAIRS = CORPUS["PAIRS"]
prepare = CORPUS["prepare"]


class ReadabilityTests(unittest.TestCase):
    def test_sheets_cover_every_task_without_answers(self):
        expected = {"original": {"parsing", "borrowing", "output", "cleanup", "paired", "ownership"},
                    "workflows": {"offset", "lookup", "field"}}
        self.assertEqual(set(CORPUS["SUITES"]), set(expected))
        for suite, topics in expected.items():
            self.assertEqual(set(CORPUS["SUITES"][suite]), topics)
            tasks = [topic + "-" + mode for topic in topics for mode in ("edit", "repair")]
            prefix = "" if suite == "original" else suite + "-"
            for kind in ("human", "agent"):
                with (FIXTURES / f"{prefix}{kind}.csv").open(encoding="utf-8", newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertCountEqual([row.pop("task") for row in rows], tasks)
                self.assertTrue(all(value == "" for row in rows for value in row.values()))

    def test_held_out_workflow_repairs_match_all_file_and_data_cases(self):
        for topic, pair in CORPUS["SUITES"]["workflows"].items():
            with self.subTest(topic=topic), tempfile.TemporaryDirectory() as work:
                folder = Path(work) / "starter"
                prepare(topic + "-repair", folder, "trial_lime")
                path = folder / "main.crk"
                source = path.read_text(encoding="utf-8")
                broken, fixed = (pair[key].replace(pair["identifier"], "trial_lime")
                                 for key in ("broken", "example"))
                self.assertEqual(source.count(broken), 1)
                path.write_text(source.replace(broken, fixed), encoding="utf-8")
                program = checked(path)
                for case in pair["cases"]:
                    self.assert_case(program, case)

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


@unittest.skipUnless(shutil.which("clang"), "native ownership key needs Clang")
class NativeOwnershipKeyTests(unittest.TestCase):
    """Only build prepared answer keys, never a participant's submission."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.obj = self.root / "allocator.o"
        subprocess.run(["clang", "-std=c11", *PIC, "-c", FIXTURES / "allocator.c", "-o", self.obj],
                       check=True, timeout=30)

    def build_key(self, mode, *, fail_later=False):
        pair = PAIRS["ownership"]
        starter = self.root / "starter"
        prepare("ownership-" + mode, starter, "trial_ash")
        path = starter / "main.crk"
        source = path.read_text(encoding="utf-8")

        def held_out(field):
            return pair[field].replace(pair["identifier"], "trial_ash")

        # Keep the intermediate owner in the repair to cover both move paths.
        before, after = ("original", "example") if mode == "edit" else ("broken", "original")
        self.assertEqual(source.count(held_out(before)), 1)
        replacement = held_out(after)
        if fail_later:
            replacement = ("let another = obtain(8) catch return 1\n"
                           "    consume(move another)\n    " + replacement)
        path.write_text(source.replace(held_out(before), replacement), encoding="utf-8")

        # Instrument the two imports in the private copy, including their call sites.
        library = starter / "handles.crk"
        text = library.read_text(encoding="utf-8")
        for symbol, probe in (("malloc(", "trial_allocate("), ("free(", "trial_release(")):
            self.assertEqual(text.count(symbol), 2)
            text = text.replace(symbol, probe)
        library.write_text(text, encoding="utf-8")
        out = self.root / "out"
        build = subprocess.run([sys.executable, ROOT / "crank", "build", path, "--target", "native",
                                "--foreign-object", self.obj, "-o", out],
                               capture_output=True, text=True, timeout=120)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        return out / PROGRAM_EXE

    def check_run(self, program, failure, status, stdout, trace):
        ran = subprocess.run([program], cwd=self.root, capture_output=True, text=True, timeout=10,
                             env={**os.environ, "TRIAL_FAILURE": str(failure)})
        self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (status, stdout, trace))

    def check_cases(self, mode):
        program = self.build_key(mode)
        traces = {"allocation succeeds": (0, "allocated\nfreed\n"),
                  "allocation returns null": (1, "null\n")}
        cases = PAIRS["ownership"]["cases"]
        self.assertCountEqual([case["input"] for case in cases], traces.keys())
        for case in cases:
            with self.subTest(case=case["input"]):
                failure, trace = traces[case["input"]]
                self.check_run(program, failure, case["status"], case["stdout"], trace)

    def test_direct_transfer(self):
        self.check_cases("edit")

    def test_repaired_transfer_through_local(self):
        self.check_cases("repair")

    def test_failed_second_acquisition_releases_first_handle(self):
        program = self.build_key("edit", fail_later=True)
        self.check_run(program, 2, 1, "released\n", "allocated\nnull\nfreed\n")
