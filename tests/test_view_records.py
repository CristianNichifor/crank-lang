"""Records with read-only views, lent while other views of the same bytes are live (tools/checks/view_records.py)."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.semantics.origins import Origins  # noqa: E402
from tools.checks import view_records as programs  # noqa: E402
from tools.checks.ownership_programs import check  # noqa: E402

PRINTED = '''10 1234|4|whole 4|1|2|3|4|text 3|2|3|4|shown 4|1|2|3|4|0 0 1 7 2|word 3|2|3|4|data 4|1|2|3|4|1|2|3 122|1 1|2 122|3 0|4 0
1 1 0|3 1 4|5 5 4|2 2|out 4|1|2|3|4|arr 3|4|2|3|last 4|1|2|3|4|now 3|110|101|119|11 4|60|0 0 4|exit 3|2|3|4|d 3|5|6|7|9'''.replace('\n', '|').split('|')

REPLACED = '''set 1|before 1 109|dead 3|dead 1 99|set 3|set 3|set 21|set 21|set 23|set 23|set 41|set 41|rounds 41 92 43 93
stop 1 5|go 3 99|else 4 98|reads 1 3 2|set 3|field 3 5|instance 1 99|task 1 99|task 99 98'''.replace('\n', '|').split('|')

MOVED = 'old 3|new 1 99|set 3 2|set 4 1|set 21 2|set 2 1|set 21 2|set 2 1|21 43|add 3|ref 3|add 4|ref 4|add 4|ref 4|4 11'.split('|')


class ViewRecordTests(unittest.TestCase):
    def test_the_fixtures_match_on_every_backend(self):
        for name, printed in (('view-record-beside-source', PRINTED), ('replaced-record-places', REPLACED), ('replaced-record-moves', MOVED)):
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(name=name, backend=backend):
                    run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, ROOT / 'tests' / 'pass' / f'{name}.crk'],
                                         capture_output=True, text=True, encoding='utf-8', cwd=ROOT)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    self.assertEqual(run.stdout.splitlines(), printed)

    def test_the_random_programs_find_a_rule_that_forgets_own_storage(self):
        right = Origins.pinned_by
        def forgets(self, holder, alone):
            held = right(self, holder, alone)
            return held if held is self.views[holder] else set()
        with patch.object(Origins, 'pinned_by', forgets):
            found = [finding for seed in range(40) for _, finding in [programs.examine(seed, ())] if finding]
        self.assertTrue(any('after its storage was written' in finding for finding in found), found)

    def test_the_random_programs_find_a_rule_that_keeps_the_places_of_a_replaced_record(self):
        with patch.object(Origins, 'replace', lambda self, identity: None):
            found = [programs.examine(seed, ())[1] for seed in (58, 75, 119)]
        self.assertEqual(found, ['a view is read after its storage was written: accepted'] * 3)
        self.assertEqual([programs.examine(seed, ())[1] for seed in (58, 75, 119)], [None] * 3)

    def test_the_random_programs_find_a_rule_that_forgets_mut_views_or_refs(self):
        right = Origins.replace
        for seed, forgotten in ((181, lambda info: 'moves' in info), (286, lambda info: info['type'].name == 'ref')):
            def careless(self, identity):
                before = self.rebound_task_loans
                right(self, identity)
                self.rebound_task_loans = before | {item for item in self.rebound_task_loans if type(item) is not int or not forgotten(self.info[item])}
            with self.subTest(seed=seed):
                with patch.object(Origins, 'replace', careless):
                    self.assertEqual(programs.examine(seed, ())[1], 'a view is read after its storage was written: accepted')
                self.assertIsNone(programs.examine(seed, ())[1])

    def test_the_replay_refuses_what_that_rule_lets_into_a_call(self):
        source = (ROOT / 'tests' / 'reject' / 'replaced-record-call.crk').read_text(encoding='utf-8')
        swap = 's = S { out: b[0..], text: a[0..] }'
        self.assertIn(f'    {swap}\n    set(mut s.out, v)\n', source)
        for body in (f'{swap} set(mut s.out, v)', f'for _ in 0..3 {{ set(mut s.out, v[0..1]) {swap} }}',
                     f'for i in 0..3 {{ let w = s.text if i == 1 {{ {swap} }} set(mut s.out, w) }}'):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as work:
                program = source.replace(f'{swap}\n    set(mut s.out, v)', body)
                self.assertEqual(check(program, work)[0], 'E172')
                with patch.object(Origins, 'replace', lambda self, identity: None): code, message, _ = check(program, work)
                self.assertEqual(code, 'crash')
                self.assertIn('cannot rederive disjoint descriptor loans', message)


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
@unittest.skipIf(sys.platform == 'win32', 'the sanitizers of this check need a POSIX Clang')
class RandomProgramTests(unittest.TestCase):
    def test_random_programs_print_what_the_model_prints(self):
        happened = set()
        for seed in range(60):
            what, finding = programs.examine(seed, tuple(programs.BACKENDS) if seed < 6 else ('interpreter',))
            with self.subTest(seed=seed): self.assertIsNone(finding)
            happened.add(what)
        self.assertLessEqual({'accepted, only records written', 'accepted, storage written', 'refused E172'}, happened)


if __name__ == '__main__':
    unittest.main()
