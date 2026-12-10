"""Small call closures used across native units are defined in the header."""
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import CBackend
from ir import lower
from modules import ModuleLoader


class NativeHeaderInlineTests(unittest.TestCase):
    def test_imported_kernel_closure_moves_into_the_header(self):
        _, checker, diagnostics, _ = ModuleLoader().load(ROOT / "benchmarks" / "programs" / "fmt-ints" / "main.uni")
        self.assertEqual(diagnostics, [])
        backend = CBackend(lower(checker))
        backend.generate()
        symbols = {name.rsplit("__", 1)[-1]: symbol for name, symbol in backend.function_symbols.items()}
        for name in ("decimal_u64", "u64_decimal_max", "decimal_length", "write_decimal"):
            definition = re.compile(r"^static inline [^\n;]*\b" + symbols[name] + r"\([^\n;]*\)\n\{", re.M)
            self.assertRegex(backend.native_header, definition, name)
            for unit, body in backend.native_modules.items():
                self.assertNotRegex(body, re.compile(r"\b" + symbols[name] + r"\([^\n;]*\)\n\{", re.M), (unit, name))
        # Exported and unreferenced kernels keep their single unit definition.
        self.assertNotIn(symbols["octal_u64"] + "(", backend.native_header)


if __name__ == "__main__":
    unittest.main()
