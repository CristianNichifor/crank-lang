"""Platform CI event routing, merge checkout and report identity."""
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import ci_windows_focus as focus
from scripts import ci_windows_reuse as reuse


class WindowsScheduleTests(unittest.TestCase):
    def test_pull_requests_are_focused_and_full_runs_retain_all_reports(self):
        workflow = (focus.ROOT / reuse.WORKFLOW).read_text(encoding='utf-8')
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
        self.assertCountEqual([f"platform-{part['part']}-{part['shard']}-windows-9-1" for part in full],
                              [reuse.artifact_name({'id': 9}, name) for name in reuse.JOBS])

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
