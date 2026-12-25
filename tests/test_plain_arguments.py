"""Plain values read from what an earlier argument lends as mut (tools/checks/plain_arguments.py)."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Checker  # noqa: E402
from crank_lang.semantics.origins import Origins  # noqa: E402
from tools.checks import plain_arguments as programs  # noqa: E402

LITERALS = '''number 20|pair 23 5|at 22 23|at 6 7|sizes 1 2 3|wide 5 62 63 3|point 7 6|span 3 6 7 5 3 4|array 5 2 20|some 5|point 22 23
number 21|at 6 7|5|number 60|at 22 23|at 22 23|pair 20 10|pair 20 10|7 6|503 502|13 7 6 7|at 503 502|500 503 502 500|number 500
pair 3 4|77|5|number 140|5|pair 6 6|5|pair 14 6|5|wide 140 6 7 9|pair 10 11|77|6 140 142|places 2 5 2 5'''.replace('\n', '|').split('|')
PLACES = '''id 120|id 121|id 123|two 123 1230002 2 2|two 24 24 3 24|point 25 34|point 126 127|big 27 27 34 28|big 128 128 135 129|ids 1 29
maybe 30|point 32 31|big 131 131 138 132|32 131|after 32 1 0 2 34 5|after 135 1 5 1 34 5|49 40 143 142 40 41 141|40 41 47|1 78 40
147 40|40 140 240 240|91|3 247|91|read 6 51'''.replace('\n', '|').split('|')

BEFORE = 'square 1|at 3 4|marked 8|marked 1|square 11|point 4 6|all 6 1|at 3 4|square 9|70'.split('|')


class PlainArgumentTests(unittest.TestCase):
    def test_fixtures_match_on_every_backend(self):
        for name, expected in (('literal-argument-beside-mut.crk', LITERALS), ('plain-argument-beside-mut.crk', PLACES),
                               ('new-value-before-mut.crk', BEFORE)):
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(fixture=name, backend=backend):
                    run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, ROOT / 'tests' / 'pass' / name],
                                         capture_output=True, text=True, cwd=ROOT)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    self.assertEqual(run.stdout.splitlines(), expected)


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
@unittest.skipIf(sys.platform == 'win32', 'the sanitizers of this check need a POSIX Clang')
class RandomProgramTests(unittest.TestCase):
    def test_random_programs_print_what_the_model_prints(self):
        happened = set()
        for seed in range(60):
            backends = tuple(programs.BACKENDS) if seed < 6 else ('interpreter',)
            what, finding = programs.examine(seed, backends)
            with self.subTest(seed=seed): self.assertIsNone(finding)
            happened.add(what)
        self.assertLessEqual({'accepted, only reads', 'accepted, writes inside', 'refused E112'}, happened)

    def test_the_random_programs_find_a_missing_rule(self):
        whole = lambda _, node, parameter: node.attrs.get('binding', 0)
        with patch.object(Checker, 'lent_again', lambda *_: True), patch.object(Origins, 'fixed_owner', whole), \
                patch.object(Origins, 'check_write', lambda *_: None):
            found = [finding for seed in range(120) if programs.Program(seed).stale for _, finding in [programs.examine(seed, ())] if finding]
        self.assertTrue(any('stale' in finding for finding in found), found)

    def test_distinct_numbers_are_numbers(self):
        source = '''distinct type Key = u32
type Row { key: Key, n: u32 }
fn put(row: mut Row, key: Key, n: u32) { row.key = Key.wrap(0) row.n = 0 print(Key.unwrap(key), n) }
fn main() {
    mut row = Row { key: Key.wrap(4), n: 5 }
    put(mut row, row.key, Key.unwrap(row.key))
    row.n = 6
    put(mut row, Key.wrap(row.n), row.n)
}
'''
        with tempfile.TemporaryDirectory() as work:
            code, message, typed = programs.check(source, work)
            self.assertEqual((code, message), ('ok', ''))
            for backend in programs.BACKENDS:
                with self.subTest(backend=backend): self.assertEqual(programs.attempt(backend, typed, work), '4 4\n6 6\n')


if __name__ == '__main__':
    unittest.main()
