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


    def test_loop_condition_facts_end_with_the_loop(self):
        # Past the loop i == s.len, so the read must trap as in the interpreter.
        source_text = """module tests.loop_facts_leak

fn after(s: []u8) -> u8 {
    mut i: usize = 0
    while i < s.len { i += 1 }
    return s[i]
}

fn main(host: Host) -> !i32 {
    let text = [3]u8 {1, 2, 3}
    print(after(text))
    return 0
}
"""
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'leak.crk')
            source.write_text(source_text)
            run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', 'direct-wasm',
                                  str(source)], capture_output=True, timeout=120, cwd=tmp)
            self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn(b'unreachable', run.stdout + run.stderr)


if __name__ == '__main__':
    unittest.main()
