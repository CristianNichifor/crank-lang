"""process.Children on the interpreter: the tests of test_process_children."""
from pathlib import Path
import sys
import unittest

from tests import test_process_children as children

ROOT = Path(__file__).resolve().parents[1]


class InterpreterTests(children.Programs, unittest.TestCase):
    @classmethod
    def prepare(cls):
        return [sys.executable, str(ROOT / "crank.py"), "run", "--backend", "interpreter", "--steps", "9000000", str(cls.source), "--"]

    # The interpreter says how long it ran.
    def finish(self, program, seconds=60): return [line for line in super().finish(program, seconds) if "interpreter steps" not in line]


if __name__ == "__main__": unittest.main()
