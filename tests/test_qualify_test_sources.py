"""tools/qualify_test_sources.py: inline Crank in Python tests becomes qualified."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import qualify_test_sources as qualify  # noqa: E402

PYTHON = '''PREFIX = 'import core.utf8.{validate}\\n'
BODY = """fn twice(v: i32) -> i32 { return v * 2 }
fn main() -> !void {
    try validate([1]u8 {65})
    let x: i32 = 3
    print(x.twice())
    return
}
"""
REJECTED = "fn main() { let n: i32 = 1\\n print(n.eq(n)) }\\n"  # E228 fault case
'''


class QualifyTestSourcesTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        qualify.SCRATCH = self.root / "scratch.crk"

    def rewrite(self, text):
        path = self.root / "test_sample.py"
        path.write_text(text)
        report = []
        qualify.rewrite_python(path, report)
        return path.read_text(), report

    def test_prefix_constant_and_body_are_qualified_together(self):
        text, report = self.rewrite(PYTHON)
        self.assertIn("PREFIX = 'import \"core:utf8\"\\n'", text)
        self.assertIn("try utf8.validate([1]u8 {65})", text)
        self.assertIn("print(twice(x))", text)
        self.assertTrue(any(line.startswith("rewrote") for line in report), report)

    def test_negative_cases_keep_their_method_calls(self):
        text, _ = self.rewrite(PYTHON)
        self.assertIn("print(n.eq(n))", text)

    def test_rewrite_is_idempotent(self):
        once, _ = self.rewrite(PYTHON)
        twice, report = self.rewrite(once)
        self.assertEqual(twice, once, report)

    def test_encode_round_trips_quotes_and_escapes(self):
        import ast
        for value in ['a "b" \\\\ c\\n', "x'y\\tz", 'ends with "']:
            for quote, triple in (('"', False), ("'", False), ('"', True), ("'", True)):
                with self.subTest(value=value, quote=quote, triple=triple):
                    self.assertEqual(ast.literal_eval(qualify.encode(value, quote, triple)), value)


if __name__ == "__main__":
    unittest.main()
