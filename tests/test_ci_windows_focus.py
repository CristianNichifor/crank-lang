"""A Windows PR reports its focused checks separately from the five-job matrix."""
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from scripts import ci_windows_focus as focus
from scripts import ci_windows_reuse as reuse


class WindowsFocusTests(unittest.TestCase):
    def plan(self, *changed):
        units = [path.relative_to(focus.ROOT) for path in (focus.ROOT / 'tests').glob('test_*.py')]
        return focus.select(set(changed), units + [Path('tests/test_windows_new.py')],
                            [Path(focus.SMOKE), Path('tests/pass/changed.crk')])

    def test_baseline_and_changed_modules(self):
        baseline, smoke = self.plan('README.md')
        self.assertEqual(smoke, [focus.SMOKE])
        for name in ('windows_native_team', 'windows_new', 'iocp_peers', 'task_file_windows_identity',
                     'connected_stream', 'net_wait', 'wasm_grant_slots', 'wasm_grants_file', 'wasm_worker_network'):
            self.assertIn(f'tests/test_{name}.py', baseline)
        self.assertNotIn('tests/test_run_folders.py', baseline)
        selected, fixtures = self.plan('tests/test_run_folders.py', 'tests/pass/changed.crk',
                                       'tests/pass/deleted.crk')
        self.assertIn('tests/test_run_folders.py', selected)
        self.assertEqual(set(fixtures), {focus.SMOKE, 'tests/pass/changed.crk'})

    def test_related_suites(self):
        for path, suite in [('tools/connected_stream/run.py', 'net_batch'),
                            ('runtime/c/crank_team.h', 'native_parallel'),
                            ('crank_lang/backends/c/native_build.py', 'native_lto')]:
            with self.subTest(path=path):
                self.assertIn(f'tests/test_{suite}.py', self.plan(path)[0])

    def test_platform_exclusion_changes_select_referenced_modules(self):
        diff = b'-  "tests/test_task_scope.py::TaskScopeTest": WINDOWS_NATIVE\n'
        with patch.object(subprocess, 'check_output', side_effect=[b'tests/conftest.py\0', diff]):
            self.assertEqual(focus.changed_paths(), {'tests/conftest.py', 'tests/test_task_scope.py'})
        with patch.object(subprocess, 'check_output', side_effect=subprocess.CalledProcessError(1, 'git')):
            with self.assertRaises(subprocess.CalledProcessError):
                focus.changed_paths()

    def test_focus_cannot_replace_full_job_inventory(self):
        with self.assertRaisesRegex(ValueError, 'inventory'):
            reuse.check_job_inventory({'total_count': 1, 'jobs': [{'name': 'focused (windows-latest)', 'id': 1}]})

    def test_probe_must_run_even_if_other_tests_pass(self):
        names = ('test_scoped_jobs_drain_cancel_and_retire_partial_startup',
                 'test_two_stalls_and_one_ready_peer',
                 'test_single_worker_rotates_stalled_grants',
                 'test_file_and_ready_write_progress_beside_stalled_read',
                 'test_alias_and_wrong_peer_are_rejected',
                 'test_two_instances_cannot_consume_the_same_grant')
        cases = [f'<testcase name="{name}"></testcase>' for name in names]
        report = ('<testsuite tests="6" failures="0" errors="0" skipped="0">'
                  + ''.join(cases) + '</testsuite>')
        focus.check_units(report)
        focus.check_units(report.replace('tests="6"', 'tests="7"'))  # one passing subtest
        with self.assertRaisesRegex(ValueError, 'failed'):
            focus.check_units(report.replace('failures="0"', 'failures="1"'))
        for name, case in zip(names, cases):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, name):
                    focus.check_units(report.replace(case, ''))
                skipped = report.replace('skipped="0"', 'skipped="1"')
                with self.assertRaisesRegex(ValueError, name):
                    focus.check_units(skipped.replace(case, case.replace('</testcase>', '<skipped/></testcase>')))
