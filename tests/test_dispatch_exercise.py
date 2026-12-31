"""Check the dispatch exercise and its reference implementation, never score readers."""

from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter, Result
from tests.fixtures.dispatch_exercise.prepare import EDITS, prepare
from tools.checks.conformance import checked


class DispatchExerciseTests(unittest.TestCase):
    def report(self, program, data):
        lines = []
        result = Interpreter(program, lines.append, input_reader=BytesIO(data).read).run()
        if isinstance(result, Result):
            self.assertIsNone(result.error)
        self.assertEqual(len(lines), 1)
        return lines[0]

    def test_repairs_reveal_the_next_problem(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "reader"
            prepare(folder)
            self.assertEqual({p.name for p in folder.iterdir()}, {"TASK.md", "main.crk", "reference.md"})
            with self.assertRaises(FileExistsError):
                prepare(folder)
            path = folder / "main.crk"
            for code, (correct, starter) in zip(("E360", "E160"), EDITS[:2], strict=True):
                with self.assertRaises(Fault) as caught:
                    checked(path)
                self.assertEqual(caught.exception.diagnostic.code, code)
                source = path.read_text(encoding="utf-8")
                path.write_text(source.replace(starter, correct), encoding="utf-8")
            self.assertEqual(self.report(checked(path), b"AA\r\nABBBA"), "parcels 8 batches 5")

    def test_reference_handles_route_boundaries(self):
        program = checked(Path(__file__).parent / "fixtures" / "dispatch_exercise" / "reference.crk")
        for data, parcels, batches in [
            (b"", 0, 0), (b"\r\n\r", 0, 0), (b"X", 1, 1),
            (b"AA\r\nABBBA", 7, 3), (b"A\rA\nA", 3, 1), (b"A A", 3, 3),
            (b"\x00\xff\xff\x00", 4, 3),
        ]:
            with self.subTest(data=data):
                self.assertEqual(self.report(program, data), f"parcels {parcels} batches {batches}")
