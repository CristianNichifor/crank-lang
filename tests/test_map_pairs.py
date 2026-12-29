"""Small oracle and mocked driver checks. No native builds or measurement runs."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from tools.bench import map_pairs as pairs


class MapPairEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_heap_and_sort_share_input_and_compaction_removes_superseded_records(self):
        heap, full, compact = pairs.cases()
        self.assertEqual(heap.data, full.data)
        self.assertEqual(len(heap.expected.splitlines()), 16)
        self.assertEqual(len(full.expected.splitlines()), 512)
        self.assertTrue(full.expected.startswith(heap.expected))
        self.assertLess(len(compact.expected), len(compact.data))
        self.assertEqual(pairs.oracle._read_fixture(compact.data), pairs.oracle._read_fixture(compact.expected))

    def test_custom_separators_are_preserved_inside_quoted_keys(self):
        heap, full, semicolon, tab, compact = pairs.cases(delimiters=True)
        self.assertEqual([heap, full, compact], list(pairs.cases()))
        for case, sep, default in ((semicolon, ';', heap), (tab, '\t', full)):
            self.assertEqual(case.args, ('--delimiter', sep, *default.args))
            quoted = default.data.replace(b'item,', b'item,;\t')
            self.assertEqual(case.data, quoted.replace(b'",x', b'"' + sep.encode() + b'x'))
            self.assertEqual(case.expected, default.expected.replace(b'item,', b'item,;\t'))

    def test_only_a_recognized_old_usage_message_skips_the_base_custom_cases(self):
        with patch.object(pairs.subprocess, 'run') as command:
            command.return_value = SimpleNamespace(returncode=2, stdout=b'', stderr=b'usage: csv_counts [--top N]\n')
            self.assertFalse(pairs.base_has_delimiter('csv'))
            command.return_value.stderr = b'usage: csv_counts [--delimiter CHAR]\n'
            self.assertTrue(pairs.base_has_delimiter('csv'))
            command.return_value.stderr = b'internal error'
            with self.assertRaisesRegex(ValueError, 'unexpected'):
                pairs.base_has_delimiter('csv')

    def test_older_base_keeps_the_three_comparisons_and_labels_candidate_only_rows(self):
        row = dict(allocations=1, bytes_allocated=2, copy_calls=3, copy_bytes=4, instructions=5,
                   text_bytes=6, executable_bytes=7)
        base = {case.name: row for case in pairs.cases()}
        new = {case.name: row for case in pairs.cases(delimiters=True)}
        report = {'base': {'rows': base}, 'candidate': {'rows': new}}
        text = pairs.summary(report)
        self.assertEqual(text.count('| base |'), 3)
        self.assertEqual(text.count('| candidate |'), 5)
        self.assertIn('candidate only', text)
        report['base']['rows'] = new.copy()
        self.assertEqual(pairs.summary(report).count('| base |'), 5)
        del new['csv-tab-top-512']
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            pairs.summary(report)

    def test_profiles_use_separate_build_and_count_logical_runs_once(self):
        with patch.object(pairs.subprocess, 'run') as command:
            for profile in (False, True):
                pairs.build(self.root, self.root / 'app.crk', self.root / 'output', profile)
                self.assertEqual(pairs.PROFILE in command.call_args.args[0], profile)
        compile(pairs.PROFILE, '<profile>', 'exec')
        self.assertEqual(pairs.PROFILE.count('emit(self, destination, source, f"pairs_count({count})")'), 1)
        header = (pairs.ROOT / 'runtime/c/c_runtime.h').read_text()
        self.assertEqual(header.count('    fprintf(f,"uni-alloc-profile '), 1)

    def test_copy_profile_and_ir_are_separate_and_check_actual_output(self):
        case = pairs.Case('fixture', b'abc', b'answer')

        def run(args, *, input, env, cwd, **kwargs):
            self.assertEqual(input, case.data)
            if args[0] == 'valgrind':
                self.assertNotIn('UNI_ALLOC_PROFILE_OUT', env)
                (cwd.parent / 'counts').write_text('events: Ir\nsummary: 217\n')
            else:
                Path(env['UNI_ALLOC_PROFILE_OUT']).write_text('3 11\nuni-alloc-profile 1 4 50 4 0 0 0 50 0\n')
            return SimpleNamespace(returncode=0, stdout=b'answer', stderr=b'')

        with patch.object(pairs.subprocess, 'run', side_effect=run):
            ir = pairs.sample(case, 'app', self.root / 'release', profile=False)
            counts = pairs.sample(case, 'app', self.root / 'profile', profile=True)
            self.assertEqual(ir, dict(instructions=217, sha256=hashlib.sha256(case.expected).hexdigest()))
            self.assertEqual((counts['allocations'], counts['copy_calls'], counts['copy_bytes']), (4, 3, 11))
            self.assertNotIn('instructions', counts)

    def test_every_run_must_replace_the_exact_image_without_leaving_files(self):
        case = pairs.Case('store', b'old', b'new', store=True)

        def run(args, *, input, cwd, **kwargs):
            self.assertEqual(input, b'')
            store = cwd / 'items.kv'
            self.assertEqual(store.read_bytes(), b'old')
            if extra:
                store.write_bytes(b'new')
                (cwd / 'leftover').touch()
            return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

        with patch.object(pairs.subprocess, 'run', side_effect=run):
            for extra in (False, True):
                for profile in (False, True):
                    with self.assertRaisesRegex(ValueError, 'unexpected files' if extra else 'differs from oracle'):
                        pairs.sample(case, 'app', self.root / f'case-{extra}-{profile}', profile=profile)
