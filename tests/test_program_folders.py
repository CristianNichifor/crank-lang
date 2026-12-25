"""No Crank program below tests/ lies in a folder that nothing runs.

The corpus takes the files directly in tests/pass, tests/exit, tests/trap and
tests/reject, and main.crk in each folder of tests/reject. A program in any
other folder runs only if a unit test names the folder.
"""
from pathlib import Path
import re
import tempfile
import unittest

from tools.checks.conformance import corpus_paths

ROOT = Path(__file__).resolve().parents[1]


def forgotten(root):
    """Folders with Crank files that hold no corpus program and that no unit test names as a path part."""
    tests = root / "tests"
    known = {path.parent for paths in corpus_paths(root) for path in paths}
    folders = {path.parent for path in tests.rglob("*.crk")} - known
    texts = [path.read_text(encoding="utf-8") for path in sorted(tests.glob("test_*.py")) if path.name != Path(__file__).name]
    return sorted(folder.relative_to(root).as_posix() for folder in folders
                  if not any(re.search(rf"""["'/]{re.escape(folder.name)}["'/]""", text) for text in texts))


class ProgramFolderTests(unittest.TestCase):
    def test_every_folder_of_programs_is_run(self):
        self.assertEqual(forgotten(ROOT), [], "name these folders in a unit test that runs their programs")

    def test_a_folder_that_nothing_names_is_found(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("pass/flat", "pass/named/main", "pass/lost/main", "trap/lost-trap/main", "exit/lost-exit/main",
                         "reject/refused/main", "reject/no-main/other", "new-kind/program"):
                path = root / "tests" / f"{name}.crk"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            (root / "tests/test_some.py").write_text('MAIN = "tests/pass/named/main.crk"  # not lost-trap\n', encoding="utf-8")
            self.assertEqual(forgotten(root), ["tests/exit/lost-exit", "tests/new-kind", "tests/pass/lost",
                                               "tests/reject/no-main", "tests/trap/lost-trap"])


if __name__ == "__main__":
    unittest.main()
