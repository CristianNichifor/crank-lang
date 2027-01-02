"""Absolute Direct Wasm size and executed-work budgets (tools/bench/wasm_budgets.py)."""
import contextlib
import copy
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.bench import benchmark_programs, wasm_budgets as budgets

ROOT = Path(__file__).resolve().parents[1]
NODE = unittest.skipUnless(shutil.which('node'), 'Node.js is required')


def row(**changes):
    found = {'input_sha256': 'a' * 64,
             'static': {'module_bytes': 1000, 'code_bytes': 800, 'data_bytes': 0, 'functions': 4, 'instructions': 300},
             'dynamic': {'cost': 5000.125, 'instructions': 4000, 'op_weight': 1000, 'calls': 10, 'loads': 20,
                         'stores': 30, 'copy_bytes': 1, 'fill_bytes': 0}}
    for name, value in changes.items():
        group, _, metric = name.partition('__')
        if metric: found[group][metric] = value
        else: found[group] = value
    return found


def budget_file(**changes):
    return {'format': budgets.FORMAT, 'model': budgets.model(),
            'max_increase_percent': {'static': {'module_bytes': 1, 'code_bytes': 1}, 'dynamic': {'cost': 1}},
            'workloads': {'one': {'program': 'sort/small', **row(**changes)}}}


def measurement(**changes):
    return {'format': budgets.MEASUREMENT, 'model': budgets.model(), 'workloads': {'one': row(**changes)}}


def call(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = budgets.main([str(arg) for arg in args])
    return status, out.getvalue(), err.getvalue()


class ComparisonTests(unittest.TestCase):
    def failures(self, **changes):
        return [(item['kind'], item['metric']) for item in budgets.compare(budget_file(), measurement(**changes))
                if not item['passed']]

    def test_limit_is_inclusive_and_exact(self):
        self.assertEqual(self.failures(), [])
        self.assertEqual(self.failures(static__module_bytes=1010), [])
        self.assertEqual(self.failures(static__module_bytes=1011), [('static', 'module_bytes')])
        self.assertEqual(self.failures(dynamic__cost=5050.125), [])
        self.assertEqual(self.failures(dynamic__cost=5050.25), [('dynamic', 'cost')])

    def test_static_and_dynamic_fail_independently(self):
        self.assertEqual(self.failures(static__code_bytes=900), [('static', 'code_bytes')])
        self.assertEqual(self.failures(dynamic__cost=9000), [('dynamic', 'cost')])

    def test_explanatory_metrics_are_not_gated(self):
        self.assertEqual(self.failures(dynamic__copy_bytes=900, dynamic__stores=99, static__functions=9), [])

    def test_zero_baseline_allows_no_rise(self):
        data = budget_file()
        data['max_increase_percent']['dynamic'] = {'fill_bytes': 50}
        result = budgets.compare(data, measurement(dynamic__fill_bytes=1))
        self.assertFalse(result[-1]['passed'])

    def test_incomparable_measurements_are_errors(self):
        changed = measurement()
        changed['model']['simd_model'] = 'simd-v1'
        extra = measurement()
        extra['workloads']['two'] = row()
        missing = measurement()
        missing['workloads'] = {'two': row()}
        for case in (changed, extra, missing, measurement(input_sha256='b' * 64)):
            with self.assertRaises(budgets.BudgetError):
                budgets.compare(budget_file(), case)


class CommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.budgets, self.measured = Path(folder.name) / 'budgets.json', Path(folder.name) / 'now.json'
        self.budgets.write_text(json.dumps(budget_file()))

    def check(self, measured, *options):
        self.measured.write_text(json.dumps(measured))
        return call('check', '--budgets', self.budgets, '--measured', self.measured, *options)

    def test_exit_status_and_report(self):
        self.assertEqual(self.check(measurement())[0], 0)
        status, out, _ = self.check(measurement(dynamic__cost=6000, dynamic__loads=1020))
        self.assertEqual(status, 1)
        self.assertIn('OVER one', out)
        self.assertIn('one dynamic detail: cost 5,000.125 -> 6,000, loads 20 -> 1,020', out)
        self.assertNotIn('one static detail', out)
        status, out, _ = self.check(measurement(static__module_bytes=2000), '--json')
        self.assertEqual((status, json.loads(out)['passed']), (1, False))

    def test_size_only_regression_keeps_work_verdict(self):
        # Exercise the two CLI verdicts without depending on which benchmark
        # loops currently need a frame.
        status, out, _ = self.check(measurement(static__module_bytes=1100), '--json')
        self.assertEqual(status, 1)
        rows = json.loads(out)['rows']
        self.assertEqual({row['kind'] for row in rows if not row['passed']}, {'static'})
        self.assertEqual([row['passed'] for row in rows if row['kind'] == 'dynamic'], [True])

    def test_ratchet_reports_an_outdated_baseline(self):
        better = measurement(dynamic__cost=4000)
        status, out, _ = self.check(better)
        self.assertEqual(status, 0)
        self.assertIn('baseline out of date', out)
        self.assertEqual(self.check(better, '--ratchet')[0], 1)
        self.assertEqual(self.check(measurement(dynamic__cost=4990), '--ratchet')[0], 0)

    def test_malformed_files_are_errors_and_never_pass(self):
        broken = []
        for path, value in ((('static', 'module_bytes'), -1), (('static', 'module_bytes'), True),
                            (('dynamic', 'cost'), float('nan')), (('dynamic', 'cost'), None)):
            case = measurement()
            case['workloads']['one'][path[0]][path[1]] = value
            broken.append(case)
        gone = measurement()
        del gone['workloads']['one']['dynamic']['cost']
        broken += [gone, {**measurement(), 'format': 'other'}, {**measurement(), 'workloads': {}}, []]
        for case in broken:
            with self.subTest(case=case):
                self.assertEqual(self.check(case)[0], 2)
        for limits in ({}, {'static': {}, 'dynamic': {'cost': 1}}, {'static': {'seconds': 1}, 'dynamic': {'cost': 1}},
                       {'static': {'module_bytes': -1}, 'dynamic': {'cost': 1}}):
            self.budgets.write_text(json.dumps({**budget_file(), 'max_increase_percent': limits}))
            self.assertEqual(self.check(measurement())[0], 2, limits)
        self.budgets.write_text('{"format": 1, "format": 2}')
        self.assertIn('duplicate key', self.check(measurement())[2])

    def test_record_changes_only_measured_baselines(self):
        data = budget_file()
        data['workloads']['two'] = copy.deepcopy(data['workloads']['one'])
        self.budgets.write_text(json.dumps(data))
        self.measured.write_text(json.dumps({**measurement(dynamic__cost=6000), 'advisory': {'one': {}}}))
        status, out, _ = call('record', '--budgets', self.budgets, '--measured', self.measured)
        self.assertEqual((status, out), (0, 'one dynamic cost: 5,000.125 -> 6,000 (+20.00%)\n'))
        data['workloads']['one']['dynamic']['cost'] = 6000
        self.assertEqual(json.loads(self.budgets.read_text()), data)

    def test_partial_record_cannot_mix_counting_models(self):
        data = budget_file()
        data['workloads']['two'] = copy.deepcopy(data['workloads']['one'])
        data['model']['simd_model'] = 'simd-v1'
        self.budgets.write_text(json.dumps(data))
        before = self.budgets.read_bytes()
        self.measured.write_text(json.dumps(measurement()))
        self.assertEqual(call('record', '--budgets', self.budgets, '--measured', self.measured)[0], 2)
        self.assertEqual(self.budgets.read_bytes(), before)

    def test_unmatched_selection_is_an_error(self):
        self.assertEqual(self.check(measurement(), '--only', 'one', '--only', 'absent')[0], 2)


class CheckedInTests(unittest.TestCase):
    def test_every_budget_names_a_fixture_with_the_recorded_input(self):
        data = budgets.load_budgets()
        self.assertEqual({entry['program'].split('/')[0] for entry in data['workloads'].values() if 'program' in entry},
                         set(benchmark_programs.GENERATORS))
        for name, entry in data['workloads'].items():
            kind = 'program' if 'program' in entry else 'main'
            source, case = budgets.fixture(kind, entry[kind])
            self.assertTrue(source.is_file(), name)
            self.assertEqual(budgets.input_digest(case), entry['input_sha256'], name)

    def test_limiting_generated_sizes_keeps_the_cases(self):
        sizes = benchmark_programs.SIZES
        for workload in ('packets', 'expressions', 'split-once'):
            full = {case.name: case for case in benchmark_programs.GENERATORS[workload]()}
            for size in ('small', 'medium'):
                self.assertEqual(budgets.fixture('program', f'{workload}/{size}')[1], full[size])
        self.assertEqual(benchmark_programs.SIZES, sizes)
        with self.assertRaises(budgets.BudgetError):
            budgets.fixture('program', 'packets/absent')


@NODE
class ExecutionTests(unittest.TestCase):
    ONLY = ('--only', 'read-input/small', '--only', 'main/print-numbers')

    def test_checked_in_baselines_hold_exactly(self):
        status, out, err = call('check', *self.ONLY)
        self.assertEqual((status, err), (0, ''), out)

    def test_module_is_the_command_line_release_artifact(self):
        for kind, name in (('program', 'read-input/small'), ('main', 'print-numbers')):
            source, _ = budgets.fixture(kind, name)
            with tempfile.TemporaryDirectory() as folder:
                subprocess.run([sys.executable, 'crank', 'build', str(source.relative_to(ROOT)), '--target', 'wasm',
                                '--wasm-backend', 'direct', '--release', '-o', folder],
                               cwd=ROOT, check=True, capture_output=True, timeout=120)
                self.assertEqual((Path(folder) / 'module.wasm').read_bytes(), budgets.build_release(source), name)

    def test_debug_code_generation_is_rejected(self):
        build = budgets.direct_wasm.build
        with mock.patch.object(budgets.direct_wasm, 'build',
                               lambda *args, **options: build(*args, **{**options, 'trap_reports': True})):
            status, out, _ = call('check', '--only', 'read-input/small', '--json')
        self.assertEqual(status, 1)
        self.assertIn(('static', 'module_bytes'),
                      {(item['kind'], item['metric']) for item in json.loads(out)['rows'] if not item['passed']})

    def test_lost_frame_elision_is_rejected_by_size_and_by_work(self):
        # Keep the packet reader call in this control. A proved direct
        # word load has no callee frame to retain, so disabling frame
        # elision alone no longer exercises that cost in the packet loop.
        # Also retain the original checked offset + 1 argument. Otherwise
        # the fallback call alone benefits from guarded addition there,
        # masking some of the frame cost under the 1% work threshold.
        module = 'crank_lang.backends.direct_wasm.direct_wasm_memory'
        with mock.patch(module + '.without_frame', return_value=None), \
                mock.patch(module + '.MemoryEmitter.guarded_addition', return_value=None) as addition, \
                mock.patch(module + '.MemoryEmitter.guarded_word_load', return_value=None) as fallback:
            status, out, _ = call('check', '--only', 'json/small', '--only', 'packets/small', '--json')
        fallback.assert_called()
        addition.assert_called()
        self.assertEqual(status, 1)
        over = {(item['workload'], item['kind']) for item in json.loads(out)['rows'] if not item['passed']}
        self.assertIn(('json/small', 'static'), over)
        self.assertIn(('json/small', 'dynamic'), over)
        # With the tighter packets baseline, keeping frames also exceeds the work limit.
        self.assertIn(('packets/small', 'static'), over)
        self.assertIn(('packets/small', 'dynamic'), over)

    def test_wrong_output_and_unstable_counts_are_errors(self):
        source, case = budgets.fixture('program', 'read-input/small')
        wrong = benchmark_programs.Case(case.name, case.data, b'wrong\n')
        with mock.patch.object(budgets, 'fixture', return_value=(source, wrong)):
            status, _, err = call('check', '--only', 'read-input/small')
        self.assertEqual(status, 2)
        self.assertIn('differs from the oracle', err)
        with mock.patch.object(budgets, 'dynamic_metrics', side_effect=[{'cost': 1}, {'cost': 2}]):
            status, _, err = call('check', '--only', 'read-input/small')
        self.assertEqual(status, 2)
        self.assertIn('two runs executed different work', err)

    def test_timings_are_advisory(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'now.json'
            self.assertEqual(call('measure', '--only', 'read-input/small', '--timings', '-o', path)[0], 0)
            found = json.loads(path.read_text())
            self.assertEqual(set(found['advisory']['read-input/small']), {'build_ms', 'node_run_ms'})
            found['advisory']['read-input/small'] = {'build_ms': 1e9, 'node_run_ms': 1e9}
            path.write_text(json.dumps(found))
            self.assertEqual(call('check', '--only', 'read-input/small', '--measured', path)[0], 0)


if __name__ == '__main__':
    unittest.main()
