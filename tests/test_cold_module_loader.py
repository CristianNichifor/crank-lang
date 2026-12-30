"""Loading the module loader compiles no import pattern; imports read as before."""
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend import modules
from crank_lang.frontend.frontend import Fault, Parser

ROOT = Path(__file__).resolve().parents[1]

# Records the patterns that modules.py itself compiles while it is imported.
PROBE = """
import re, sys
compiled, original = [], re.compile
def record(pattern, flags=0):
    if sys._getframe(1).f_globals.get("__name__") == "crank_lang.frontend.modules": compiled.append(pattern)
    return original(pattern, flags)
re.compile = record
from crank_lang.frontend import modules
print(*compiled, sep="\\n")
"""


def imported(value, named=None):
    token = Parser("fn main() { }").t
    return modules.parse_import(SimpleNamespace(value=value, token=token), named)


class ColdModuleLoader(unittest.TestCase):
    def test_import_compiles_only_the_reserved_name_pattern(self):
        process = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stdout.splitlines(), [r"m\d+__"])

    def test_compiler_paths_are_unchanged(self):
        file = Path(modules.__file__).resolve()
        self.assertEqual(modules.BUNDLED_CORE, file.parents[2] / "core")
        self.assertEqual(modules.COMPILER_ENUMS, file.parent / "compiler_enums")

    def test_import_forms(self):
        for value, expected in (
                ("math.{sum}", ("math", ("sum",), None)),
                ("a.b.{sum,average};", ("a.b", ("sum", "average"), None)),
                ('"core:text"', ("core:text", (), "text")),
                ('"core:text"ast;', ("core:text", (), "t"))):
            with self.subTest(value=value): self.assertEqual(imported(value), expected)

    def test_refused_imports_keep_their_codes(self):
        for value, code in (("math", "E203"), ("math.{}", "E203"), ("", "E203"),
                            ('"core:"', "E290"), ('"core:text".{a}', "E290"), ('"other:text"', "E291")):
            with self.subTest(value=value), self.assertRaises(Fault) as caught: imported(value)
            self.assertEqual(caught.exception.diagnostic.code, code)

    def test_collection_names_are_still_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(modules._collection_flags([f"lib_1={folder}"]), {"lib_1": Path(folder).absolute()})
            for name in ("1lib", "a-b", ""):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "expects name=dir"):
                    modules._collection_flags([f"{name}={folder}"])

    def test_a_program_with_a_selective_import_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "numbers.crk").write_text("export fn one() -> i32 {\n    return 1\n}\n")
            main = Path(folder) / "main.crk"
            main.write_text("import numbers.{one}\n\nfn main() {\n    print(one())\n}\n")
            process = subprocess.run([sys.executable, "crank", "run", str(main)], cwd=ROOT, capture_output=True,
                                     text=True, timeout=60)
            self.assertEqual((process.returncode, process.stdout), (0, "1\n"), process.stderr)


if __name__ == "__main__":
    unittest.main()
