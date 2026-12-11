"""Direct Wasm shares the native range-fact rules: same output, same final trap."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_native_bounds_facts import SOURCE

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = b'2 2 0 99 32\n49 50\n6 0\n99 50 0 50\n82 84 32\n52 0\n14 9 3\n52 52\n1 1 0 0\n'


class DirectBoundsFactsTests(unittest.TestCase):
    def test_proven_reads_match_the_interpreter_and_unproven_reads_trap(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'bounds.crk')
            source.write_text(SOURCE)
            run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', 'direct-wasm',
                                  str(source)], capture_output=True, timeout=120, cwd=tmp)
            self.assertTrue(run.stdout.startswith(EXPECTED), run.stdout + run.stderr)
            self.assertIn(b'unreachable', run.stdout + run.stderr)


if __name__ == '__main__':
    unittest.main()
