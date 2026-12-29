"""Platform CI event routing, merge checkout and report identity."""
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import ci_platform_corpus as corpus
from scripts import ci_windows_focus as focus


class NightlyConcurrencyTests(unittest.TestCase):
    def test_only_schedules_throttle_the_long_matrices(self):
        for workflow, job, limit, width in [('fuzz-nightly', 'safety', 4, 7),
                                            ('platforms-windows', 'platform', 3, 5)]:
            with self.subTest(workflow=workflow):
                path = focus.ROOT / '.github/workflows' / f'{workflow}.yml'
                text = path.read_text(encoding='utf-8')
                strategy = text.split(f'\n  {job}:\n', 1)[1].split('      matrix:', 1)[0]
                self.assertIn('      fail-fast: false\n', strategy)
                self.assertIn("      max-parallel: ${{ github.event_name == 'schedule' && "
                              + str(limit) + " || " + str(width) + " }}\n", strategy)
                if job == 'safety':
                    groups = re.search(r'(?m)^        group: \[(.+)\]$', text).group(1).split(', ')
                    self.assertCountEqual(groups, ['views', 'records', 'ownership', 'features',
                                                   'destruction', 'tasks', 'values'])
                    self.assertEqual(len(groups), width)


class WindowsScheduleTests(unittest.TestCase):
    def test_pull_requests_are_focused_and_full_runs_retain_all_reports(self):
        workflow = (focus.ROOT / '.github/workflows/platforms-windows.yml').read_text(encoding='utf-8')
        triggers = workflow.split('\non:\n', 1)[1].split('\npermissions:', 1)[0]
        self.assertCountEqual(re.findall(r'^  (\w+):', triggers, re.M),
                              ['schedule', 'workflow_dispatch', 'pull_request'])
        self.assertIn("cron: '43 2 * * *'", triggers)
        matrix = re.search(r"fromJSON\(github.event_name == 'pull_request' &&\s*"
                           r"'([^']+)'\s*\|\|\s*'([^']+)'\)", workflow)
        self.assertIsNotNone(matrix)
        focused, full = map(json.loads, matrix.groups())
        self.assertEqual(focused, [dict(part='focused', shard=0)])
        self.assertIn("fetch-depth: ${{ matrix.part == 'focused' && 2 || 1 }}", workflow)
        self.assertIn('python -m scripts.ci_windows_focus', workflow)
        self.assertIn('PLATFORM_UNIT_SHARD: ${{ matrix.shard }}/4', workflow)
        self.assertIn('if: always()\n        uses: actions/upload-artifact@', workflow)
        self.assertIn('name: platform-${{ matrix.part }}-${{ matrix.shard }}-windows-'
                      '${{ github.run_id }}-${{ github.run_attempt }}', workflow)
        self.assertCountEqual([(part['part'], part['shard']) for part in full],
                              [('units', 0), ('units', 1), ('units', 2), ('units', 3), ('corpus', 0)])

    def test_windows_corpus_requires_native_and_all_other_backends(self):
        path = corpus.ROOT / 'tests/pass/a.crk'
        log = io.StringIO()
        with (patch.object(corpus.sys, 'platform', 'win32'),
              patch.object(corpus.sys, 'argv', ['corpus', '--jobs', '1']),
              patch.object(corpus, 'files_with_tests', return_value=[path]),
              patch.object(corpus, 'run', side_effect=lambda f, b: (f, b, Mock(returncode=0), 0.1)),
              patch('sys.stdout', log)):
            self.assertEqual(corpus.main(), 0)
        self.assertEqual(log.getvalue().splitlines(), [
            '1 files with tests on win32; backends: interpreter, native, wasm, direct-wasm',
            *(f'ok   tests/pass/a.crk [{backend}] 0.1 s' for backend in ('interpreter', 'native', 'wasm', 'direct-wasm')),
            '4 of 4 runs passed; 0 file runs skipped by named backend gaps'])

    def test_changed_paths_use_merge_first_parent_even_for_renames(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def git(*args):
                subprocess.run(['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid',
                                '-c', 'commit.gpgsign=false', *args], cwd=root,
                               check=True, capture_output=True, timeout=30)

            git('init', '-b', 'base')
            (root / 'tests').mkdir()
            (root / 'tests/test_old.py').write_text('# original\n')
            git('add', '.')
            git('commit', '-m', 'base')
            git('checkout', '-b', 'topic')
            git('mv', 'tests/test_old.py', 'tests/test_new.py')
            git('commit', '-m', 'rename')
            git('checkout', 'base')
            (root / 'unrelated').touch()
            git('add', '.')
            git('commit', '-m', 'base advanced')
            git('merge', '--no-edit', 'topic')
            with patch.object(focus, 'ROOT', root):
                self.assertEqual(focus.changed_paths(), {'tests/test_old.py', 'tests/test_new.py'})
