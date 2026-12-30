"""The choice of unit test modules for the quick local check."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import preflight, test_selection as selection


class SelectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def files(self, **texts):
        for name, text in texts.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return selection.Files(self.root, texts)

    def test_relation_follows_imports_named_files_and_crank_modules(self):
        files = self.files(**{
            'crank_lang/a.py': 'from crank_lang import b\n',
            'crank_lang/b.py': '"""See crank_lang/c.py."""\n',
            'crank_lang/c.py': '',
            'core/json.crk': 'import "base:mem"\n',
            'base/mem.crk': '',
            'tests/pass/case.crk': 'import "core:json"\n',
            'tests/helper.py': 'from crank_lang import (\n    a,\n)\n',
            'tests/test_import.py': 'import helper\n',
            'tests/test_fixture.py': 'SOURCE = "tests/pass/case.crk"\n',
            'tests/test_program.py': "SOURCE = 'import \"core:json\"\\n'\n",
            'tests/test_none.py': ''})
        self.assertEqual(files.distances('tests/test_import.py'),
                         {'tests/test_import.py': -1, 'tests/helper.py': 0, 'crank_lang/a.py': 1, 'crank_lang/b.py': 2})
        self.assertEqual(files.distances('tests/test_fixture.py')['base/mem.crk'], 2)
        tests = [name for name in files.names if name.startswith('tests/test_')]
        scores = selection.relation(files, tests, ['core/json.crk'])
        self.assertEqual(set(scores), {'tests/test_fixture.py', 'tests/test_program.py'})
        self.assertGreater(scores['tests/test_program.py'], scores['tests/test_fixture.py'])
        self.assertEqual(selection.relation(files, tests, ['crank_lang/c.py', 'deleted.py']), {})

    def test_compiler_scans_cover_files_without_imports(self):
        types = 'tests/test_integer_types.py'
        modules = 'tests/test_module_imports.py'
        source = 'crank_lang/frontend/error_data.py'
        tool = 'tools/checks/fuzz_differential.py'
        files = self.files(**{types: '', modules: '', source: 'import unrelated',
                              tool: '', 'unrelated.py': ''})
        self.assertEqual(list(selection.suggestions(files, [source, tool, 'README.md'])), [
            ('tests.test_integer_types', [source, tool]),
            ('tests.test_module_imports', [source])])
        self.assertEqual(set(selection.relation(files, [types, modules], iter([source]))),
                         {types, modules})
        self.assertEqual(selection.relation(files, [types, modules], ['unrelated.py']), {})
        self.assertEqual(list(selection.suggestions(files, ['crank_lang/__main__.py'])), [
            ('tests.test_integer_types', ['crank_lang/__main__.py'])])
        self.assertEqual(list(selection.suggestions(files, ['crank_lang_extra/a.py'])), [])

    def test_suggest_lists_direct_classes_by_source_without_import_or_build(self):
        temps = 'backend/wasm_temps.py'
        tidy = 'backend/tidy.py'
        files = self.files(**{
            temps: '', tidy: '',
            'tests/test_wasm_join.py': """
from backend.wasm_temps import join_temporaries, narrow_extended_locals as narrow
from backend import tidy as cleanup
raise AssertionError('discovery must never import tests')

class JoinTests:
    def test_join(self): join_temporaries()

class HighHalfTests:
    def test_high(self): narrow()

class OtherTests:
    def test_tidy(self): cleanup.run()
"""})
        with (mock.patch.object(preflight, 'ROOT', self.root),
              mock.patch.object(selection, 'tracked_files', return_value=files.names),
              mock.patch.object(selection, 'changed_files', return_value=[temps]) as diff,
              mock.patch.object(preflight, 'compile_bytecode') as compile_files,
              mock.patch.object(preflight, 'gates') as gates,
              mock.patch('sys.stdout', io.StringIO()) as out):
            self.assertEqual(preflight.main(['--suggest', temps, tidy]), 0)
            diff.assert_not_called()
            self.assertEqual(out.getvalue().splitlines()[1:], [
                f'tests.test_wasm_join.JoinTests  # {temps}',
                f'tests.test_wasm_join.HighHalfTests  # {temps}',
                f'tests.test_wasm_join.OtherTests  # {tidy}'])
            out.truncate(0)
            out.seek(0)
            self.assertEqual(preflight.main(['--base', 'topic', '--suggest']), 0)
            diff.assert_called_once_with(self.root, 'topic')
            self.assertIn('HighHalfTests', out.getvalue())
            self.assertNotIn('OtherTests', out.getvalue())
            compile_files.assert_not_called()
            gates.assert_not_called()

    def test_list_never_starts_a_build_or_falls_through_to_full_gates(self):
        with (mock.patch.object(preflight, 'compile_bytecode') as compile_files,
              mock.patch.object(preflight, 'quick', return_value=0) as quick,
              mock.patch.object(preflight, 'gates') as gates,
              mock.patch('sys.stderr', io.StringIO())):
            self.assertEqual(preflight.main(['--quick', '--list', '--jobs', '2']), 0)
            quick.assert_called_once_with('origin/dev', 150, 2, True)
            with self.assertRaises(SystemExit):
                preflight.main(['--list'])
            compile_files.assert_not_called()
            gates.assert_not_called()

    def test_suggest_keeps_direct_module_hints_when_no_class_is_known(self):
        files = self.files(**{
            'tool.py': '', 'case.txt': '',
            'tests/test_a.py': 'import tool as t\ndef helper(): t.check()',
            'tests/test_b.py': 'import tool\ndef unfinished(',
            'tests/test_c.py': 'fixture = "case.txt"',
            'tests/test_d.py': '', 'tests/test_unrelated.py': ''})
        self.assertEqual(list(selection.suggestions(files, ['tool.py', 'case.txt', 'tests/test_d.py'])), [
            ('tests.test_a', ['tool.py']), ('tests.test_b', ['tool.py']),
            ('tests.test_c', ['case.txt']), ('tests.test_d', ['tests/test_d.py'])])

    def test_plan_keeps_changed_and_fast_modules_and_fills_the_budget_with_related_slow_ones(self):
        tests = [f'tests/test_{name}.py' for name in ('changed', 'far', 'huge', 'near', 'new', 'unrelated')]
        times = {'test_changed': 900, 'test_far': 20, 'test_near': 20, 'test_huge': 500, 'test_unrelated': 6}
        scores = {'tests/test_near.py': 3, 'tests/test_far.py': 1, 'tests/test_huge.py': 50}

        def plan(budget):
            picked, left = selection.plan(tests, {'tests/test_changed.py'}, times, scores, budget, 8)
            self.assertEqual(sorted(picked + left), tests, 'every module is either run or reported as left to CI')
            return [Path(test).stem.removeprefix('test_') for test in picked]
        self.assertEqual(plan(1), ['changed', 'new'])
        self.assertEqual(plan(116), ['changed', 'new', 'near'])
        self.assertEqual(plan(150), ['changed', 'new', 'near', 'far'])

    def test_batches_run_every_test_of_every_module_once(self):
        picked = [f'tests/test_{number}.py' for number in range(40)]
        work = selection.batches(picked, {'test_7': 70, 'test_8': 6}, 2)
        self.assertEqual(sorted(test for names, part, _ in work for test in names if part == 0), sorted(picked))
        self.assertEqual(sorted((part, parts) for names, part, parts in work if names == ['tests/test_7.py']),
                         [(0, 3), (1, 3), (2, 3)])

    def test_missing_or_damaged_times_count_as_fast(self):
        self.assertEqual(selection.load_times(self.root), {})
        self.files(**{selection.TIMES: '[1, 2'})
        self.assertEqual(selection.load_times(self.root), {})
        picked, left = selection.plan(['tests/test_a.py'], set(), {}, {}, 0, 8)
        self.assertEqual((picked, left), (['tests/test_a.py'], []))

    def test_refresh_takes_times_from_receipts_and_drops_fast_and_deleted_modules(self):
        self.files(**{selection.TIMES: json.dumps({'test_kept': 9, 'test_deleted': 50, 'test_faster': 40,
                                                           'test_faster.A.one': 30}),
                      'tests/test_kept.py': '', 'tests/test_faster.py': '', 'tests/test_slow.py': ''})
        for shard, outcomes in enumerate(([('test_slow.A.one', 4), ('test_faster.A.one', 1)],
                                          [('test_slow.A.two', 25), ('test_slow.A.old', None)],
                                          [('test_slow.A.two', 90)], [('test_slow.A.two', 24)])):
            path = self.root / f'receipts/{shard}/unit.receipt.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({'outcomes': [
                {'raw_id': name} | ({} if seconds is None else {'seconds': seconds}) for name, seconds in outcomes]}))
        self.assertEqual(selection.refresh(self.root, self.root / 'receipts'), {'test_kept': 9, 'test_slow': 29, 'test_slow.A.two': 25})
        self.assertEqual(selection.load_times(self.root), {'test_kept': 9, 'test_slow': 29, 'test_slow.A.two': 25})
        with self.assertRaises(SystemExit):
            selection.refresh(self.root, self.root / 'tests')


if __name__ == '__main__':
    unittest.main()
