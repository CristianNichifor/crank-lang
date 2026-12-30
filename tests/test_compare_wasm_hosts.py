"""Offline large Wasm comparisons use only synthetic artifacts."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import compare_wasm_hosts as hosts
from test_wasm_application_profile import synthetic_measurement


class WasmHostComparisonTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.report, _ = synthetic_measurement()
        self.x64 = self.artifact('x86_64', self.report)

    def artifact(self, arch, report, *, revision='a' * 40, version='v24.11.1'):
        folder = self.root / arch
        folder.mkdir(exist_ok=True)
        (folder / 'host.txt').write_text(
            f'{revision}\nPython 3.14.0\n{version}\nclang version 22\nLinux\nArchitecture:    {arch}\n',
            encoding='utf-8')
        (folder / 'profiles.json').write_text(json.dumps(report), encoding='utf-8')
        return folder

    def test_orders_stay_separate_and_ratios_pair_by_round(self):
        row = self.report['workloads']['sort']
        row['engines']['direct-wasm']['guest_ms'] = [1, 6, 2, 20]
        row['engines']['clang-wasm']['guest_ms'] = [2, 2, 2, 10]
        row['guest_ratios'] = [0.5, 3, 1, 2]
        arm = self.artifact('aarch64', self.report)
        summary = hosts.compare([arm, self.x64])
        self.assertEqual(summary, hosts.compare([self.x64, arm]))
        self.assertNotIn('Missing', summary)
        self.assertIn('| sort | x64 | 6.00 | 4.00 | 1.500 | 1.500 | 1.500 | 0/4 |', summary)
        self.assertIn('| sort | arm64 | 4.00 | 2.00 | 1.500 | 0.750 | 2.500 | 1/4 |', summary)
        for name in ('sort', 'split-once', 'log-summary', 'group-by'):
            self.assertEqual(summary.count(f'| {name} |'), 2)

    def test_group_by_rejects_mismatched_programs(self):
        self.report['workloads']['group-by']['engines']['direct-wasm']['sha256'] = 'f' * 64
        with self.assertRaisesRegex(ValueError, 'group-by: different direct-wasm module'):
            hosts.compare([self.x64, self.artifact('aarch64', self.report)])

    def test_single_artifact_never_implies_both_hosts_ran(self):
        self.assertIn('Missing arm64 evidence.', hosts.compare([self.x64]))
        arm = self.artifact('aarch64', self.report)
        self.assertIn('Missing x64 evidence.', hosts.compare([arm]))
        with self.assertRaisesRegex(ValueError, 'duplicate x64'):
            hosts.compare([self.x64, self.x64])
        with self.assertRaisesRegex(ValueError, 'host metadata'):
            hosts.compare([self.artifact('unknown', self.report)])

    def test_mixed_artifacts_fail_before_printing(self):
        for changes in ({'revision': 'b' * 40}, {'version': 'v23.0.0'}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, 'revision'):
                hosts.compare([self.x64, self.artifact('aarch64', self.report, **changes)])
        for target, key, wrong, message in (
                (self.report, 'node_flags', [], 'flags'),
                (self.report, 'first_engine', ['direct-wasm'] * 4, 'alternating'),
                (self.report['workloads']['sort'], 'guest_ratios', [1] * 4, 'inconsistent'),
                (self.report['workloads']['split-once']['input'], 'sha256', 'f' * 64, 'input'),
                (self.report['workloads']['log-summary']['engines']['clang-wasm'], 'sha256', 'f' * 64, 'module')):
            with self.subTest(key=key), patch.dict(target, {key: wrong}), self.assertRaisesRegex(ValueError, message):
                hosts.compare([self.x64, self.artifact('aarch64', self.report)])

    def test_cli_prints_no_partial_evidence_on_invalid_second_artifact(self):
        arm = self.artifact('aarch64', self.report)
        (arm / 'profiles.json').write_text('{}', encoding='utf-8')
        with (patch('sys.argv', ['compare_wasm_hosts', str(self.x64), str(arm)]),
              redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out,
              self.assertRaises(SystemExit) as failure):
            hosts.main()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn('incomplete profile', err.getvalue())
        self.assertEqual(out.getvalue(), '')

    def test_guest_timings_exclude_revision_deltas(self):
        changed = deepcopy(self.report)
        changed['matched_base'] = True
        for row in changed['workloads'].values():
            for result in row['engines'].values():
                result['base'] = deepcopy(result)
                result['base']['sha256'] = 'f' * 64
                result['instruction_delta'] = 0
        self.assertEqual(hosts.compare([self.x64]), hosts.compare([self.artifact('x86_64', changed)]))
