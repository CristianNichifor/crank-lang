"""Small mocked pairs only. No compiler, guest or large input runs here."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools.bench import optimization_trials as trials

programs = trials.programs


class TrialTests(unittest.TestCase):
    def test_selects_each_affected_cell_once(self):
        config = 'applications/config_check/main.crk'
        direct = 'crank_lang/backends/direct_wasm/direct_wasm.py'
        self.assertEqual(trials.scope_for([config]), 'config')
        self.assertEqual(trials.scope_for([direct]), 'direct')
        self.assertEqual(trials.scope_for([config, direct]), 'config+direct')
        for path in trials.NBODY_PATHS:
            self.assertEqual(trials.scope_for([path]), 'nbody')
            self.assertEqual(trials.scope_for([path, config, direct]), 'all')
            self.assertEqual(trials.scope_for([path, config]), 'config+nbody')
            self.assertEqual(trials.scope_for([path, direct]), 'direct+nbody')
        self.assertEqual(trials.scope_for([trials.WORKFLOW]), 'all')
        with self.assertRaises(ValueError):
            trials.scope_for(['applications/config_check/oracle.py', 'applications/log_summary/main.crk'])

        def cells(scope):
            return [(name, key) for name, keys in trials.engines(scope).items() for key in keys]

        self.assertEqual(cells('config'), [('config-check', key) for key in ('unified-release', *programs.WASM)])
        self.assertEqual(cells('direct'), [(name, 'direct-wasm') for name in ('config-check', 'log-summary', 'group-by')])
        self.assertEqual(cells('nbody'), [('nbody', 'unified-release')])
        for scope in trials.SCOPES:
            parts = ('config', 'direct', 'nbody') if scope == 'all' else scope.split('+')
            self.assertCountEqual(cells(scope), {item for part in parts for item in cells(part)})

    def test_workflow_only_triggers_for_trial_inputs(self):
        workflow = (programs.ROOT / trials.WORKFLOW).read_text()
        paths = workflow.split('    paths:\n', 1)[1].split('permissions:', 1)[0]
        self.assertEqual([line.strip().removeprefix('- ') for line in paths.splitlines()],
                         [trials.WORKFLOW, 'applications/config_check/*.crk',
                          'crank_lang/backends/direct_wasm/**', *trials.NBODY_PATHS])
        self.assertIn("if: steps.select.outputs.scope != 'direct'", workflow)
        self.assertNotIn('ci_bootstrap.sh', workflow)

    def test_build_uses_each_trees_compiler_and_program(self):
        with tempfile.TemporaryDirectory() as work, patch.object(trials.subprocess, 'run') as command, \
                patch.object(programs, 'artifact_inventory', return_value={'direct-wasm': {}}):
            tree = Path(work) / 'base'
            out = Path(work) / 'bin'
            trials.build(tree, out, 'group-by', 'direct-wasm')
            self.assertEqual(command.call_args.kwargs['cwd'], tree)
            args = command.call_args.args[0]
            self.assertEqual(args[1:4], ['crank', 'build', str(Path('benchmarks/programs/group-by/main.crk'))])
            self.assertIn('--release', args)
            self.assertEqual(args[args.index('--wasm-backend') + 1], 'direct')
            self.assertEqual(args[-1], str(out / 'direct-wasm'))

    def test_native_nbody_checks_every_case_and_pairs_each_size(self):
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        # Generate the real corpus with a stand-in for the expensive energy calculation.
        with patch.object(programs, 'nbody_energies', side_effect=lambda n: (10, n)):
            cases = {case.name: case for case in programs.nbody()}
        calls = []

        def execute(dest, engine, case, tools):
            calls.append((dest.name, case.name))
            self.assertIs(case, cases[case.name])
            return {'status': case.status}, {'process_ms': 4 if dest.name == 'base' else 3}

        with patch.object(programs, 'execute', side_effect=execute):
            cell = trials.trial('nbody', 'unified-release', cases, dirs, {})
        self.assertEqual(set(cell['checks']), set(cases))
        for size in programs.SIZES:
            record = cell if size == 'large' else cell['other_sizes'][size]
            self.assertEqual(record['ratios'], [0.75] * 20)
            self.assertEqual(record['orders'].count(trials.ARMS), 10)
            for arm in trials.ARMS:
                self.assertEqual(calls.count((arm, size)), 21)
        report = {'base_sha': 'before', 'host': {'git_head': 'after'}, 'complete': True,
                  'workloads': {'nbody': {'engines': {'unified-release': cell}}}}
        summary = trials.summary(report)
        for size in programs.SIZES:
            self.assertIn(f'| nbody | {size} | unified-release | process_ms |', summary)

    def test_matching_native_binaries_still_must_match_independent_energy(self):
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        with patch.object(programs, 'nbody_energies', return_value=(1, 2)):
            cases = {case.name: case for case in programs.nbody()}
        seen = []

        def run(args, case, *, timeout):
            seen.append(case.name)
            bad = case.name == 'medium' and seen.count('medium') > 2
            return SimpleNamespace(returncode=case.status, stdout=b'1 3\n' if bad else case.stdout, stderr=b'')

        with patch.object(programs, 'run_case', side_effect=run):
            with self.assertRaisesRegex(ValueError, 'unified-release/medium: expected'):
                trials.trial('nbody', 'unified-release', cases, dirs, {})
        self.assertEqual(seen.count('medium'), 3)

    def test_nbody_reference_uses_standard_flags_and_archives_native_evidence(self):
        with tempfile.TemporaryDirectory() as work, patch.object(trials.subprocess, 'run') as command, \
                patch.object(programs, 'artifact_inventory', return_value={'c': {'sha256': 'abc'}}), \
                patch.object(programs, 'execute', return_value=({'status': 0}, {})) as execute:
            root = Path(work)
            tools = {'clang': 'clang', 'objdump': 'objdump'}
            case = programs.Case('large', b'10', b'ok')
            result = trials.nbody_reference(root, root / 'out', {'large': case}, tools)
            execute.assert_called_once_with(root, 'c', case, tools)
            self.assertIn('-O3', result['command'])
            self.assertEqual(command.call_args.args[0], ['objdump', '-d', programs.artifact(root, 'c')])
            self.assertTrue((root / 'out/program.asm').is_file())
            (root / 'unified-release').mkdir()
            for name in ('build.json', 'module.c'):
                (root / 'unified-release' / name).write_text(name)
            trials.save_native_evidence(root, 'unified-release', root / 'base', tools)
            for name in ('build.json', 'module.c'):
                self.assertEqual((root / 'base' / name).read_text(), name)

    def run_pair(self, key):
        cases = {name: programs.Case(name, b'shared input', b'ok', stderr=b'')
                 for name in (*trials.EDGES['config-check'], 'large')}
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        return trials.trial('config-check', key, cases, dirs, {'node': 'node'})

    def test_balanced_pairs_use_native_process_and_wasm_guest_times(self):
        for key in ('unified-release', *programs.WASM):
            order = []

            def execute(dest, engine, case, tools):
                self.assertEqual(engine, key)
                if case.name == 'large':
                    order.append((dest.name, case))
                return {}, {'guest_ms': 4 if dest.name == 'base' else 2,
                            'process_ms': 10 if dest.name == 'base' else 12}

            with self.subTest(key=key), patch.object(programs, 'execute', side_effect=execute):
                cell = self.run_pair(key)
                rounds = 10 if key in programs.WASM else 20
                self.assertEqual([arm for arm, _ in order[:2]], list(trials.ARMS))
                self.assertTrue(all(case is order[0][1] for _, case in order))
                self.assertEqual([arm for arm, _ in order[2:]], [arm for pair in cell['orders'] for arm in pair])
                self.assertEqual(cell['orders'].count(trials.ARMS), rounds // 2)
                for previous, current in zip(cell['orders'], cell['orders'][1:]):
                    self.assertEqual(previous, current[::-1])
                self.assertEqual(cell['ratios'], [0.5 if key in programs.WASM else 1.2] * rounds)

    def test_timed_invocation_after_validation_still_checks_every_result(self):
        for field, value in (('status', 1), ('stdout_base64', 'eA=='), ('consumed_bytes', 0), ('stderr', b'bad')):
            calls = []

            def run(args, case, *, timeout):
                calls.append(case.name)
                metrics = {'guest_ms': 2, 'status': 0, 'stdout_base64': base64.b64encode(case.stdout).decode(),
                           'consumed_bytes': len(case.data)}
                # Two edge cases plus one large warmup on each arm precede timing.
                if len(calls) == 8:
                    metrics[field] = value
                err = metrics.pop('stderr', b'')
                return SimpleNamespace(returncode=0, stdout=json.dumps(metrics).encode(), stderr=err)

            with self.subTest(field=field), patch.object(programs, 'run_case', side_effect=run):
                with self.assertRaises(ValueError):
                    self.run_pair('direct-wasm')
                self.assertEqual(calls[-4:], ['large'] * 4)

    def test_ratios_use_matched_rounds_and_reject_invalid_times(self):
        times = {'base': iter([1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024]),
                 'candidate': iter([1, 4, 2, 16, 8, 64, 32, 256, 128, 1024, 512])}

        def execute(dest, engine, case, tools):
            return {}, {'guest_ms': next(times[dest.name]) if case.name == 'large' else 1}

        with patch.object(programs, 'execute', side_effect=execute):
            cell = self.run_pair('direct-wasm')
        self.assertEqual(cell['ratios'], [2, 0.5] * 5)
        self.assertEqual(cell['median_ratio'], 1.25)
        for value in (0, -1, float('nan'), float('inf')):
            with self.subTest(value=value), patch.object(programs, 'execute', return_value=({}, {'guest_ms': value})):
                with self.assertRaisesRegex(ValueError, 'invalid guest_ms'):
                    self.run_pair('direct-wasm')

    def test_failure_retains_first_pair_and_shared_input_hash(self):
        case = programs.Case('large', b'bytes', b'ok')
        first = {'samples_ms': {'base': [4], 'candidate': [2]}, 'metric': 'process_ms',
                 'interval95': [0.5, 0.5], 'median_ratio': 0.5, 'ratios': [0.5], 'candidate_faster_rounds': 1}
        with tempfile.TemporaryDirectory() as work, patch.object(trials.shutil, 'which', side_effect=str), \
                patch.object(trials, 'revision', return_value='before'), \
                patch.object(programs, 'system_info', return_value={'git_head': 'after'}), \
                patch.dict(programs.GENERATORS, {'config-check': lambda: [case]}), \
                patch.object(trials, 'build', return_value={}), \
                patch.object(trials, 'trial', side_effect=[first, ValueError('wrong result')]):
            output = Path(work)
            with self.assertRaisesRegex(ValueError, 'wrong result'):
                trials.run(output, 'config', output)
            report = json.loads((output / 'paired.json').read_text())
            self.assertFalse(report['complete'])
            record = report['workloads']['config-check']
            self.assertEqual(record['inputs']['large']['sha256'], programs.digest(case.data))
            self.assertEqual(record['engines']['unified-release']['ratios'], [0.5])
            self.assertIn('Incomplete', (output / 'summary.md').read_text())
