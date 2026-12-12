"""The .crk source extension, the .uni grace period (E818) and the uni.py shim."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.modules import ModuleLoader, resolve_import

LIB = "export fn value() -> i32 { return 1 }\n"
MAIN = "import lib.{value}\nfn main() -> i32 { return value() - 1 }\n"


class SourceExtensionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def write(self, name, text):
        path = self.root / name
        path.write_text(text)
        return path

    def test_crk_wins_over_a_legacy_uni_file(self):
        entry = self.write("main.crk", MAIN)
        self.write("lib.uni", LIB)
        crk = self.write("lib.crk", LIB)
        self.assertEqual(resolve_import(entry, "lib"), crk)

    def test_legacy_import_resolves_and_warns_e818(self):
        entry = self.write("main.crk", MAIN)
        legacy = self.write("lib.uni", LIB)
        self.assertEqual(resolve_import(entry, "lib"), legacy)
        loader = ModuleLoader()
        _, _, diagnostics, _ = loader.load(entry)
        self.assertEqual(diagnostics, [])
        warnings = [d for d in loader.deprecations() if d.code == "E818"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("lib.uni", warnings[0].message)

    def test_crk_program_has_no_e818(self):
        entry = self.write("main.crk", MAIN)
        self.write("lib.crk", LIB)
        loader = ModuleLoader()
        loader.load(entry)
        self.assertEqual([d for d in loader.deprecations() if d.code == "E818"], [])

    def cli(self, script, *args):
        return subprocess.run([sys.executable, str(ROOT / script), *args], capture_output=True, text=True,
                              timeout=120)

    def test_legacy_entry_warns_unless_silenced(self):
        entry = self.write("old.uni", "fn main() -> i32 { return 0 }\n")
        warned = self.cli("crank", "check", str(entry))
        self.assertEqual(warned.returncode, 0, warned.stderr)
        self.assertIn("E818", warned.stderr)
        quiet = self.cli("crank", "check", "--no-deprecations", str(entry))
        self.assertEqual(quiet.returncode, 0, quiet.stderr)
        self.assertNotIn("E818", quiet.stderr)

    def test_uni_py_shim_forwards_with_one_deprecation_line(self):
        entry = self.write("main.crk", "fn main() -> i32 { return 0 }\n")
        result = self.cli("uni.py", "check", str(entry))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.splitlines()[0], "warning: uni.py is deprecated; run ./crank instead")
        self.assertEqual(result.stderr.count("deprecated"), 1)
        self.assertIn("Type and access checks passed.", result.stdout)


if __name__ == "__main__":
    unittest.main()
