"""Common CLI paths should import only the stages they use."""
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import runpy, sys
try:
    runpy.run_path('crank', run_name='__main__')
finally:
    print(*sorted(name for name in sys.modules if name.startswith('crank_lang.')), sep='\\n', file=sys.stderr)
"""


class StartupTests(unittest.TestCase):
    def modules(self, *args):
        process = subprocess.run([sys.executable, "-c", PROBE, *args], cwd=ROOT, capture_output=True,
                                 text=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr)
        return set(process.stderr.splitlines())

    def test_help_needs_no_compiler(self):
        for args in (("--help",), ("build", "--help")):
            with self.subTest(args=args):
                modules = self.modules(*args)
                self.assertNotIn("crank_lang.frontend.frontend", modules)
                self.assertNotIn("crank_lang.ir.ir", modules)

    def test_formatter_does_not_need_lowering(self):
        modules = self.modules("fmt", "--check", "examples/numeric.crk")
        self.assertIn("crank_lang.tooling.source_formatter", modules)
        self.assertNotIn("crank_lang.ir.ir", modules)

    def test_check_lowers_without_loading_the_interpreter(self):
        modules = self.modules("check", "examples/numeric.crk")
        self.assertIn("crank_lang.ir.ir", modules)
        self.assertNotIn("crank_lang.interpreter.runtime", modules)
