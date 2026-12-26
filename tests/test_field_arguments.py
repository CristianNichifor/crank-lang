"""Fields of one record that a call lends together, also beside a reference field (tools/checks/field_arguments.py)."""
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Checker  # noqa: E402
from crank_lang.semantics.origins import Origins  # noqa: E402
from tools.checks import field_arguments as programs  # noqa: E402

FIXTURE = ROOT / 'tests' / 'pass' / 'reference-fields-beside-mut.crk'
PRINTED = ['6 62 15', '6 33 304 5', '7 11 18', '6 5']
SEEDS = range(40)


def findings():
    return [finding for seed in SEEDS if (finding := programs.examine(seed, ())[1])]


class FieldArgumentTests(unittest.TestCase):
    def test_the_fixture_matches_on_every_backend(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     capture_output=True, text=True, encoding='utf-8', cwd=ROOT)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(run.stdout.splitlines()[:4], PRINTED)

    def test_the_random_programs_find_a_rule_that_takes_a_prefix_for_another_field(self):
        with patch.object(Checker, 'paths_disjoint', staticmethod(lambda left, right: bool(left) and bool(right) and left != right)), \
             patch.object(Origins, 'places_disjoint', lambda self, left, right: left[0] == right[0] and left[1] != right[1]):
            found = findings()
        # The replay of the IR finds the first one by itself, the model the second.
        self.assertTrue(any('exclusive call argument overlaps another loan' in finding for finding in found), found)
        self.assertIn('storage is lent as mut beside a ref that is read later: accepted', found)

    def test_the_random_programs_find_a_rule_that_forgets_what_a_reference_field_shows(self):
        with patch.object(Checker, 'shared_roots', Checker.read_roots), \
             patch.object(Origins, 'check_write', lambda *_: None), patch.object(Origins, 'check_read', lambda *_: None):
            self.assertIn('storage is lent as mut beside another argument: accepted', findings())

    def test_the_random_programs_find_a_rule_that_refuses_fields_apart(self):
        with patch.object(Checker, 'known_views', lambda self, ty: False):
            self.assertTrue(any('fields apart is refused' in finding for finding in findings()))


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
@unittest.skipIf(sys.platform == 'win32', 'the sanitizers of this check need a POSIX Clang')
class RandomProgramTests(unittest.TestCase):
    def test_random_programs_print_what_the_model_prints(self):
        happened = set()
        for seed in SEEDS:
            what, finding = programs.examine(seed, tuple(programs.BACKENDS) if seed == 0 else ('interpreter',))
            with self.subTest(seed=seed): self.assertIsNone(finding)
            happened.add(what)
        self.assertLessEqual({'accepted, fields apart', 'accepted, any places', 'refused E112', 'refused E172'}, happened)


if __name__ == '__main__':
    unittest.main()
