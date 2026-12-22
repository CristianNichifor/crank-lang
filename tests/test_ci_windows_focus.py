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
                     'connected_stream', 'net_wait', 'wasm_grant_slots', 'wasm_grants_file', 'wasm_worker_network',
                     'wasm_worker_io_cancel', 'c_export_errors'):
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

    def test_worker_evidence_needs_exact_positive_cases_on_their_own_shard(self):
        def case(probe, inner=''):
            cls, method = probe.rsplit('.', 1)
            return f'<testcase classname="{cls}" name="{method}">{inner}</testcase>'

        def report(probes):
            return '<testsuite>' + ''.join(case(probe) for probe in probes) + '</testsuite>'

        probes = focus.WORKER_PROBES + focus.EXPORT_PROBES
        self.assertIn('tests.test_wasm_worker_network.WasmWorkerNetworkTests.test_shared_socket_cancel_and_resume',
                      probes)
        self.assertIn('tests.test_wasm_worker_io_cancel.WasmWorkerCancellationTests.test_expired_scope_gates_both_file_reads',
                      probes)
        focus.check_workers(report(probes))
        owners = [focus.worker_probes(i, probes) for i in range(4)]
        self.assertEqual(list(map(len, owners)), [1, 2, 6, 0])
        self.assertCountEqual([probe for shard in owners for probe in shard], probes)
        for index, shard in enumerate(owners):
            xml = report(shard)
            focus.check_workers(xml, index)
            for probe in shard:
                for invalid in ('', case(probe, '<skipped/>'), case(probe, '<failure/>'),
                                case('other.' + probe), case(probe) * 2):
                    with self.subTest(probe=probe, invalid=invalid):
                        with self.assertRaisesRegex(ValueError, 'unsuccessful'):
                            focus.check_workers(xml.replace(case(probe), invalid), index)

    def test_missing_tool_cannot_silently_reduce_worker_coverage(self):
        for tool in ('node', 'clang', 'wasm-ld'):
            with self.subTest(tool=tool), patch.object(focus.shutil, 'which', side_effect=lambda name: name != tool):
                with self.assertRaisesRegex(RuntimeError, tool):
                    focus.worker_report('<testsuite/>', 3)

    def test_windows_checks_are_run_before_report_upload(self):
        workflow = (focus.ROOT / reuse.WORKFLOW).read_text(encoding='utf-8')
        self.assertIn('scripts/ci_windows_wasmtime.txt', workflow)
        self.assertIn('python -m scripts.ci_windows_focus --addon', workflow)
        self.assertLess(workflow.index('CRANK_NODE_DIR_ADDON ='), workflow.index('ci_windows_focus --addon'))
        check = workflow.index('python -m scripts.ci_windows_focus --check-shard')
        self.assertLess(workflow.index('--junitxml=outputs/platform/junit.xml'), check)
        self.assertLess(check, workflow.index('Keep the report'))

    def test_adapter_gate_includes_all_grant_tests(self):
        import ast
        tree = ast.parse((focus.ROOT / 'tests/test_worker_grant_parity.py').read_text(encoding='utf-8'))
        required = {f'test_worker_grant_parity.{cls.name}.{method.name}'
                    for cls in tree.body if isinstance(cls, ast.ClassDef)
                    for method in cls.body if isinstance(method, ast.FunctionDef) and method.name.startswith('test_')}
        self.assertTrue(required)
        self.assertLessEqual(required, set(focus.ADDON_PROBES))
        self.assertEqual(len(focus.ADDON_PROBES), len(set(focus.ADDON_PROBES)))
