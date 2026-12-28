"""Small synthetic Direct and Clang Wasm profiles. No compiler or Node process runs here."""
from collections import Counter
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import benchmark_programs as programs, wasm_budgets
from tools.bench import profile_wasm_applications as profile
from tools.profiling import wasm_instruction_profile as wasm


ROOT = Path(__file__).resolve().parents[1]
CASE = programs.Case('large', b'abc\n', b'answer\n')


def recorded(**updates):
    """Report a caller, a hot helper and an unexecuted function."""
    def function(name, entries, classes, callees=None, copied=0, filled=0):
        return {'name': name, 'entries': entries, 'classes': Counter(classes),
                'callees': Counter(callees or {}), 'op_weight': 0, 'copy_bytes': copied, 'fill_bytes': filled}

    functions = {
        5: function('main', 1, {'control': 2, 'call': 3}, {6: 3}),
        6: function('helper:scan', 3, {'load': 9, 'store': 3, 'memory_copy': 3, 'memory_fill': 3}, copied=27, filled=6),
        7: function('unused', 0, {}),
    }
    functions[5]['simd'] = {0x0: 2}
    functions[6]['simd'] = {0x0: 3}
    return {'status': CASE.status, 'stdout': CASE.stdout, 'consumed': len(CASE.data),
            'simd_model': wasm.DEFAULT_SIMD_MODEL, 'functions': functions, **updates}


class WasmApplicationProfileTests(unittest.TestCase):
    def setUp(self):
        static = {'module_bytes': 120, 'code_bytes': 80, 'data_bytes': 12, 'functions': 3, 'instructions': 11}
        self.enterContext(patch.object(wasm_budgets, 'static_metrics', return_value=static))

    def test_instrumented_execution_must_match_the_oracle_and_consume_all_input(self):
        for changed in ({'status': 1}, {'stdout': CASE.stdout.rstrip()}, {'consumed': len(CASE.data) - 1}):
            with self.subTest(changed=changed), patch.object(wasm, 'run_main', return_value=recorded(**changed)):
                with self.assertRaises(ValueError):
                    profile.profile(b'module', CASE)

    def test_reconciles_executed_instructions_and_bulk_bytes(self):
        names = {6: 'helper:scan'}
        with patch.object(wasm, 'run_main', return_value=recorded()) as run:
            found = profile.profile(b'module', CASE, names=names, stack_global=2)
        self.assertEqual(run.call_args.args[:2], (b'module', CASE.data))
        self.assertEqual(run.call_args.kwargs['names'], names)
        self.assertEqual(run.call_args.kwargs['stack_global'], 2)
        dynamic = found['dynamic']
        self.assertEqual(dynamic['total'], 23)
        self.assertEqual(sum(dynamic[key] for key in wasm.CLASSES), dynamic['total'])
        self.assertEqual([dynamic[key] for key in ('call', 'load', 'store', 'copy_bytes', 'fill_bytes')],
                         [3, 9, 3, 27, 6])
        self.assertEqual([item['name'] for item in found['hot_functions']], ['helper:scan', 'main'])

        self.assertEqual(found['simd_opcodes'], {'0xfd 0x0': 5})
        self.assertEqual(found['helpers'], found['hot_functions'][:1])

    def test_executed_calls_include_imports_but_omit_unexecuted_functions(self):
        functions = recorded()['functions']
        functions[5]['callees'].update({0: 1, 7: 0})
        self.assertEqual(profile.call_graph(functions), [
            {'name': 'helper:scan', 'index': 6, 'entries': 3, 'targets': []},
            {'name': 'main', 'index': 5, 'entries': 1, 'targets': [
                {'name': 'helper:scan', 'index': 6, 'calls': 3},
                {'name': 'func[0]', 'index': 0, 'calls': 1}]}])

    def test_direct_names_belong_to_the_bytes_written_for_timing(self):
        emitter = SimpleNamespace(left_out=None, stack_global=4, functions={'main': 2},
                                  helpers={('scan', 'i32'): 6}, equalities={('u64',): 8})

        def release(source):
            profile.DirectWasmBackend.generate(SimpleNamespace(left_out={'unused'}))
            return profile.DirectWasmBackend.generate(emitter)

        with (tempfile.TemporaryDirectory() as folder,
              patch.object(profile.DirectWasmBackend, 'generate', return_value=b'compiled'),
              patch.object(wasm_budgets, 'build_release', side_effect=release)):
            dest = Path(folder)
            binary, names, stack = profile.build('log-summary', 'direct-wasm', dest)
            self.assertEqual(programs.artifact(dest, 'direct-wasm').read_bytes(), binary)
        self.assertEqual((binary, stack), (b'compiled', 4))
        self.assertEqual(names, {2: 'main', 6: 'helper:scan:i32', 8: 'equality:u64'})

    def measure(self):
        def build(workload, engine, dest):
            return engine.encode(), None, 0

        def execute(dest, engine, case, tools):
            return {}, {'guest_ms': 6 if engine == 'direct-wasm' else 4, 'process_ms': 100}

        with (patch("builtins.print"), patch.object(profile, "large_case", return_value=CASE),
              patch.object(profile, 'build', side_effect=build),
              patch.object(wasm, 'run_main', return_value=recorded()),
              patch.object(programs, 'execute', side_effect=execute) as run):
            report = profile.measure()
        return report, run.call_args_list

    def test_guest_pairs_compare_the_same_input_and_alternate_order(self):
        report, calls = self.measure()
        profile.validate(json.loads(json.dumps(report, allow_nan=False)))
        self.assertEqual(set(report['workloads']), {'log-summary', 'group-by', 'config-check'})
        self.assertIn('| log-summary | direct-wasm | 6.00 | 1.500 |', profile.summary(report))
        self.assertEqual(len(calls), len(profile.WORKLOADS) * 2 * profile.PAIRS)
        for call in calls:
            self.assertEqual(call.args[2], CASE)
        order = [call.args[1] for call in calls]
        for offset in range(0, len(order), 4):
            pair = order[offset:offset + 2]
            self.assertCountEqual(pair, profile.ENGINES)
            self.assertEqual(order[offset + 2:offset + 4], pair[::-1])
        for workload in report['workloads'].values():
            self.assertEqual(workload['guest_ratios'], [1.5] * profile.PAIRS)
            for engine, row in workload['engines'].items():
                self.assertEqual(row['sha256'], programs.digest(engine.encode()))

    def test_same_profiler_and_input_for_base_and_candidate(self):
        def build(workload, key, dest):
            path = programs.artifact(dest, key)
            path.parent.mkdir()
            binary = b'base' if dest.name == workload else b'candidate'
            path.write_bytes(binary)
            return binary, {6: 'helper:scan'}, 2

        def run(binary, data, **kwargs):
            self.assertEqual(data, CASE.data)
            self.assertEqual(kwargs['names'], {6: 'helper:scan'})
            self.assertEqual(kwargs['stack_global'], 2)
            result = recorded()
            if binary == b'base':
                result['functions'][5]['classes']['control'] += 10
            return result

        with (tempfile.TemporaryDirectory() as folder, patch('builtins.print'),
              patch.object(profile, 'large_case', return_value=CASE),
              patch.object(profile, 'build', side_effect=build),
              patch.object(wasm, 'run_main', side_effect=run),
              patch.object(programs, 'execute', return_value=({}, {'guest_ms': 4}))):
            profile.build_base(Path(folder))
            report = profile.measure(Path(folder))
        profile.validate(report)
        self.assertIn('| log-summary | direct-wasm | 33 | 23 | -10 |', profile.summary(report))
        for workload in report['workloads'].values():
            for engine in workload['engines'].values():
                self.assertEqual(engine['instruction_delta'], -10)
                self.assertEqual(engine['base']['sha256'], programs.digest(b'base'))
        engine['instruction_delta'] = 1
        with self.assertRaises(ValueError):
            profile.validate(report)
        del engine['base']
        with self.assertRaises(ValueError):
            profile.validate(report)

    def test_incomplete_measurements_are_refused(self):
        report, _ = self.measure()
        profile.validate(report)
        cases = report['workloads']
        workload = cases['log-summary']
        engines = workload['engines']
        direct = engines['direct-wasm']
        for target, key, incomplete in (
            (cases, 'group-by', None),
            (engines, 'clang-wasm', None),
            (workload, 'guest_ratios', workload['guest_ratios'][:-1]),
            (direct, 'guest_ms', direct['guest_ms'][:-1]),
            (direct, 'guest_ms', [float('nan')] * profile.PAIRS),
            (direct['static'], 'instructions', 0),
            (direct['dynamic'], 'total', 24),
            (direct['dynamic'], 'call', None),
            (direct, 'hot_functions', []),
            (direct, 'call_graph', []),
        ):
            with self.subTest(key=key), patch.dict(target):
                if incomplete is None:
                    del target[key]
                else:
                    target[key] = incomplete
                with self.assertRaises(ValueError):
                    profile.validate(report)

    def test_a_partial_run_cannot_publish_a_comparison(self):
        with (tempfile.TemporaryDirectory() as folder,
              patch.dict(os.environ, GITHUB_ACTIONS='true'),
              patch.object(sys, 'argv', ['profile', '--output-dir', folder]),
              patch.object(profile, 'measure', return_value={'workloads': {}})):
            with self.assertRaises(ValueError):
                profile.main()
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_workflow_runs_the_comparison_and_retains_failed_evidence(self):
        workflow = (ROOT / '.github/workflows/wasm-application-evidence.yml').read_text(encoding='utf-8')
        self.assertIn('workflow_dispatch:', workflow)
        self.assertIn('pull_request:', workflow)
        self.assertIn('tests/test_wasm_application_profile.py', workflow)
        self.assertIn('tools/bench/profile_wasm_applications.py --output-dir', workflow)
        self.assertIn('crank_lang/backends/**', workflow)
        self.assertIn('github.event.pull_request.base.sha', workflow)
        self.assertIn('--build-base', workflow)
        self.assertIn('--base-modules', workflow)
        self.assertIn('GITHUB_STEP_SUMMARY', workflow)
        self.assertIn('actions/upload-artifact@', workflow)
        self.assertIn('if: always()', workflow)
        self.assertNotIn('continue-on-error: true', workflow)
