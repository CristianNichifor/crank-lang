import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import gcc_emitted_c


class ConstructTests(unittest.TestCase):
    def test_inventory_names_builtins_and_extensions(self):
        found = gcc_emitted_c.constructs(
            "x = __builtin_add_overflow(a, b, &c); y = __extension__ ({ 1; });"
            " __attribute__((weak)) int z; unsigned __int128 w;")
        self.assertEqual(found["__builtin_*"], {"__builtin_add_overflow": 1})
        self.assertEqual(found["statement expression"], {"({": 1})
        self.assertEqual(found["__attribute__"], {"weak": 1})
        self.assertEqual(found["__int128"], {"__int128": 1})

    def test_discovery_skips_invalid_examples(self):
        programs = gcc_emitted_c.discover()
        self.assertIn(Path("examples/enums.uni"), programs)
        self.assertFalse(any("invalid" in p.parts for p in programs))


@unittest.skipUnless(shutil.which("gcc") and shutil.which("clang"), "gcc and clang required")
class GccSubsetTests(unittest.TestCase):
    def test_subset_matches_clang_output(self):
        subset = ["examples/enums.uni", "examples/errors.uni", "benchmarks/programs/nbody/main.uni"]
        with tempfile.TemporaryDirectory() as temp:
            report_path = Path(temp) / "report.json"
            status = gcc_emitted_c.main([*subset, "--jobs", "2", "--json", str(report_path)])
            report = json.loads(report_path.read_text())
        self.assertEqual(status, 0)
        self.assertEqual(report["totals"], {"same": len(subset)})


if __name__ == "__main__":
    unittest.main()
