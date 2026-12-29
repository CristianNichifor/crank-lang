"""Normal parser sessions need neither dense index types nor flat byte lookup."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class InternerStartupTests(unittest.TestCase):
    def test_parser_clones_without_loading_index_types(self):
        probe = """
import sys
import crank
assert crank.main(["check", sys.argv[1]]) == 0
assert "crank_lang.frontend.compiler_data" not in sys.modules
from crank_lang.frontend.interner import Interner
symbols = Interner()
symbol = symbols.intern("name")
clone = symbols.clone()
assert clone.find("name") == symbol
assert "crank_lang.frontend.compiler_data" not in sys.modules
assert clone.find_bytes(b"name") == symbol
from crank_lang.frontend import compiler_data
assert compiler_data.Interner is Interner
assert len(symbols.index) == 0
assert len(clone.index) == 1
"""
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text("fn main() {}\n")
            result = subprocess.run([sys.executable, "-c", probe, str(entry)], cwd=Path(__file__).resolve().parents[1],
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
