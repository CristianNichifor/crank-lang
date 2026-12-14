"""Every compiler module can be imported, also one that no other test reads."""
import importlib
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class ModuleImportTests(unittest.TestCase):
    def test_every_module_can_be_imported(self):
        files = [path.relative_to(ROOT) for path in sorted((ROOT / "crank_lang").rglob("*.py")) if path.name != "__main__.py"]
        self.assertGreater(len(files), 100)
        for path in files:
            parts = path.with_suffix("").parts
            with self.subTest(str(path)):
                importlib.import_module(".".join(parts[:-1] if parts[-1] == "__init__" else parts))


if __name__ == "__main__":
    unittest.main()
