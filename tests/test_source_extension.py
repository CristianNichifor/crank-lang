"""Crank sources end in .crk; no other extension is searched."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader, resolve_import


class SourceExtensionTests(unittest.TestCase):
    def test_an_import_resolves_the_crk_file_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entry = root / "main.crk"
            entry.write_text("import lib.{value}\nfn main() -> i32 { return value() }\n")
            (root / "lib.uni").write_text("pub fn value() -> i32 { return 0 }\n")
            self.assertEqual(resolve_import(entry, "lib"), root / "lib.crk")
            with self.assertRaises(Fault) as raised: ModuleLoader().load(entry)
            self.assertEqual(raised.exception.diagnostic.code, "E202")


if __name__ == "__main__":
    unittest.main()
