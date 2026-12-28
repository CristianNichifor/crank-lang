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
