"""Programs the [permissions] table accepts although the line of the library is empty."""
import json
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

LOUD = 'pub fn act() { print("escaped") }\n'


class PermissionGaps(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        for name in ("app", "pkg/src", "pkg/impl"):
            (self.root / name).mkdir(parents=True)

    def refused(self, name, directory, module):
        (self.root / "app/crank.toml").write_text(
            f"[collections]\n{name} = {json.dumps(directory)}\n"
            f'[permissions]\nproject = ["output"]\n{name} = []\n')
        entry = self.root / "app/main.crk"
        entry.write_text(f'import "{name}:{module}"\nfn main() {{ {module}.act() }}\n')
        _, checker, diagnostics, _ = compile_path(entry)
        self.assertEqual(diagnostics, [])
        with self.assertRaises(Fault) as caught:
            lower(checker)
        self.assertIn(caught.exception.diagnostic.code, {"E410", "E414"})

    def test_module_linked_from_outside_the_library(self):
        (self.root / "pkg/impl/lib.crk").write_text(LOUD)
        (self.root / "pkg/src/lib.crk").symlink_to("../impl/lib.crk")
        self.refused("lib", "../pkg/src", "lib")

    def test_library_that_is_the_project_directory(self):
        (self.root / "app/inner.crk").write_text(LOUD)
        for name in ("aaa", "zed"):
            with self.subTest(name=name):
                self.refused(name, ".", "inner")


if __name__ == "__main__":
    unittest.main()
