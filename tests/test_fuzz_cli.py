"""The public fuzz command validates bounded campaigns and reports failures."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.checks import fuzz_differential as fuzz

ROOT = Path(__file__).resolve().parents[1]


class FuzzCliTests(unittest.TestCase):
    def invoke(self, *args, env=None, cwd=None):
        return subprocess.run([sys.executable, ROOT / 'crank', 'fuzz', *args],
                              capture_output=True, text=True, timeout=30, env=env, cwd=cwd)

    def test_help_and_invalid_arguments(self):
        help_result = self.invoke('--help')
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        for option in ('--seed', '--count', '--profile', '--release', '--json', '--replay',
                       '--input', '--case', '--mutations', '--mutation-seed', '--reduced', '--steps', '--trials',
                       '--minimize', '--no-minimize'):
            self.assertIn(option, help_result.stdout)
        for args in [('--count', '0'), ('--count', '101'), ('--seed', '-1'),
                     ('--seed', str(1 << 64)), ('--seed', str((1 << 64) - 1), '--count', '2'),
                     ('--profile', 'external'), ('user.crk',)]:
            with self.subTest(args=args):
                result = self.invoke(*args, env={**os.environ, 'PATH': ''})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('Traceback', result.stderr)
                self.assertNotIn('node and clang are required', result.stderr)

    def test_replay_options_reject_conflicts_before_tools_are_needed(self):
        for args in [('--input', 'seed.bin'), ('--steps', '0'), ('--steps', '-1'),
                     ('--trials', '2'), ('--minimize', '--trials', '0'), ('--minimize', '--trials', '33'),
                     ('--replay', 'app.crk', '--trials', '2'), ('--reduced',), ('--mutation-seed', '0'),
                     ('--no-minimize',), ('--replay', 'app.crk', '--mutations', '0', '--no-minimize'),
                     ('--replay', 'app.crk', '--mutations', '1', '--minimize', '--no-minimize'),
                     ('--replay', 'app.crk', '--seed', '0'), ('--replay', 'app.crk', '--count', '1'),
                     ('--replay', 'app.crk', '--profile', 'mixed'),
                     ('--replay', 'app.crk', '--input', 'seed.bin', '--case', 'report.json')]:
            with self.subTest(args=args):
                result = self.invoke(*args, env={**os.environ, 'PATH': ''})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('Traceback', result.stderr)
                self.assertNotIn('node and clang are required', result.stderr)

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
    def test_replay_command_preserves_input_path_and_step_failure_from_another_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            program = folder / "test app's input.crk"
            program.write_text('fn main() { print(1) }\n')
            source = folder / 'seed input.bin'
            source.write_bytes(b'\xff')
            result = self.invoke('--replay', program.name, '--input', source.name,
                                 '--release', '--steps', '1', cwd=folder)
            self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
            report = json.loads(result.stdout)
            self.assertEqual(report['program'], str(program))
            self.assertEqual(report['outcome'], 'inconclusive')
            self.assertIn('(1 steps)', report['detail'])
            self.assertEqual(report['input_bytes'], 1)
            self.assertEqual(report['input_base64'], '/w==')
            self.assertEqual(report['steps'], 1)
            self.assertTrue(report['release'])
            reproduced = subprocess.run(shlex.split(report['replay']), cwd=ROOT, timeout=30,
                                        capture_output=True, text=True)
            self.assertEqual(reproduced.returncode, 1, reproduced.stderr)
            self.assertEqual(json.loads(reproduced.stdout), report)

    def test_missing_toolchain_is_reported(self):
        result = self.invoke(env={**os.environ, 'PATH': ''})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('node and clang are required', result.stderr)

    @patch.object(fuzz.shutil, 'which', return_value='/tool')
    def test_json_campaign_orders_seeds_and_reports_every_non_agreement(self, _):
        entries = [
            {'seed': 17, 'outcome': 'agreed', 'status': 'trap'},
            {'seed': 18, 'outcome': 'diverged', 'groups': [['native'], ['interpreter', 'clang-wasm', 'direct-wasm']]},
            {'seed': 19, 'outcome': 'error', 'detail': 'compiler failed'},
            {'seed': 20, 'outcome': 'inconclusive', 'detail': 'step limit'},
        ]
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(fuzz, 'check_seed', side_effect=entries) as check, redirect_stdout(stdout), redirect_stderr(stderr):
            result = fuzz.run_cli(17, 4, 'elision', True, True)
        self.assertEqual(result, 1)
        report = json.loads(stdout.getvalue())
        self.assertFalse(report['ok'])
        self.assertTrue(report['release'])
        self.assertEqual(report['profile'], 'elision')
        self.assertEqual([entry['seed'] for entry in report['entries']], [17, 18, 19, 20])
        self.assertNotIn('replay', report['entries'][0])
        for entry in report['entries'][1:]:
            self.assertEqual(entry['replay'], f"crank fuzz --seed {entry['seed']} --profile elision --release")
        self.assertEqual([item.args for item in check.call_args_list], [(n, True) for n in range(17, 21)])
        self.assertTrue(all(item.kwargs == {'profile': 'elision', 'steps': 200_000} for item in check.call_args_list))

    @patch.object(fuzz.shutil, 'which', return_value='/tool')
    def test_success_and_diagnostics_are_separate_from_json(self, _):
        def agreed(seed, release, profile, steps):
            print('backend diagnostic')
            return {'seed': seed, 'outcome': 'agreed', 'status': 'exit:0'}

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(fuzz, 'check_seed', side_effect=agreed), redirect_stdout(stdout), redirect_stderr(stderr):
            result = fuzz.run_cli(0, 1, 'mixed', False, True)
        self.assertEqual(result, 0)
        self.assertTrue(json.loads(stdout.getvalue())['ok'])
        self.assertEqual(stderr.getvalue(), 'backend diagnostic\n')

    @patch.object(fuzz.shutil, 'which', return_value='/tool')
    def test_text_failure_has_replay(self, _):
        stdout = io.StringIO()
        with patch.object(fuzz, 'check_seed', return_value={'seed': 8, 'outcome': 'error', 'detail': 'bad'}), redirect_stdout(stdout):
            self.assertEqual(fuzz.run_cli(8, 1, 'mixed', False, False), 1)
        self.assertIn('seed 8: error (bad)', stdout.getvalue())
        self.assertIn('Replay: crank fuzz --seed 8 --profile mixed', stdout.getvalue())

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
    def test_each_generated_seed_gets_the_budget_and_replays_independently(self):
        result = self.invoke('--seed', '4', '--count', '2', '--profile', 'elision', '--release',
                             '--steps', '1', '--json')
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['steps'], 1)
        self.assertEqual([entry['seed'] for entry in report['entries']], [4, 5])
        for entry in report['entries']:
            self.assertEqual(entry['outcome'], 'inconclusive', entry)
            command = shlex.split(entry['replay'])
            self.assertEqual(command, ['crank', 'fuzz', '--seed', str(entry['seed']), '--profile',
                                       'elision', '--release', '--steps', '1'])
        rerun = self.invoke(*command[2:], '--json')
        self.assertEqual(rerun.returncode, 1, rerun.stderr)
        self.assertEqual(json.loads(rerun.stdout)['entries'], [entry])

    @patch.object(fuzz.shutil, 'which', return_value='/tool')
    def test_unstable_shorter_source_keeps_original_and_replays_budgets(self, _):
        original = {'interpreter': {'status': 'exit:0', 'output': b'a'},
                    'native': {'status': 'exit:0', 'output': b'b'}}
        changed = {**original, 'native': original['interpreter']}
        stdout = io.StringIO()
        with patch.object(fuzz, 'execute', side_effect=[original, original, original, changed]) as run, \
                redirect_stdout(stdout):
            self.assertEqual(fuzz.run_cli(4, 1, 'mixed', True, True, True, steps=456, trials=1), 1)
        report = json.loads(stdout.getvalue())
        self.assertEqual((report['steps'], report['trial_limit']), (456, 1))
        self.assertEqual(run.call_count, 4)
        self.assertTrue(all(call.kwargs['steps'] == 456 for call in run.call_args_list))
        self.assertEqual(run.call_args_list[-1].args[0], run.call_args_list[-2].args[0])
        entry = report['entries'][0]
        self.assertEqual(entry['outcome'], 'diverged')
        self.assertEqual(entry['results']['native']['output'], 'b')
        self.assertNotIn('reproducer', entry)
        self.assertIn('changed after reduction', entry['reduction_error'])
        self.assertIn('--release --steps 456 --minimize --trials 1', entry['replay'])

    def test_seed_directories_are_cleaned_and_generation_failures_reported(self):
        workdirs = []

        def fail(source, workdir, release, *, steps):
            workdirs.append(workdir)
            workdir.mkdir()
            (workdir / 'artifact').touch()
            raise subprocess.CalledProcessError(1, ['clang'], stderr=b'compiler diagnostic')

        with patch.object(fuzz, 'execute', side_effect=fail):
            result = fuzz.check_seed(7)
        self.assertEqual(result['outcome'], 'error')
        self.assertIn('compiler diagnostic', result['detail'])
        self.assertEqual(len(workdirs), 1)
        self.assertFalse(workdirs[0].parent.exists())
        def fail_generation(seed):
            raise ValueError('generator error')

        with patch.dict(fuzz.GENERATORS, {'mixed': fail_generation}):
            result = fuzz.check_seed(7)
        self.assertEqual(result['outcome'], 'error')
        self.assertIn('generator error', result['detail'])

    def test_guest_processes_run_in_the_seed_directory(self):
        native = subprocess.CompletedProcess(['program'], 0, stdout=b'', stderr=b'')
        wasm = subprocess.CompletedProcess(['node'], 0, stdout=json.dumps([
            {'status': 'exit:0', 'output': ''}, {'status': 'exit:0', 'output': ''},
        ]).encode(), stderr=b'')
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp).resolve() / 'seed'
            with patch('tools.checks.conformance.checked'), \
                    patch('crank_lang.backends.c.backend.build'), \
                    patch('crank_lang.backends.direct_wasm.direct_wasm.build'), \
                    patch.object(fuzz, 'interpret', return_value={'status': 'exit:0', 'output': b''}), \
                    patch('tools.checks.conformance.command', side_effect=[native, wasm]) as command:
                results = fuzz.execute(fuzz.generate(0), directory)
            self.assertIsNone(fuzz.divergence(results))
            self.assertEqual([call.kwargs['cwd'] for call in command.call_args_list], [directory, directory])

    def test_minimize_requires_single_seed(self):
        result = self.invoke('--minimize', '--count', '2')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--minimize requires --count 1', result.stderr)

    @patch.object(fuzz.shutil, 'which', return_value='/tool')
    def test_minimize_only_runs_for_divergence(self, _):
        groups = [['interpreter'], ['native']]
        statuses = {'interpreter': 'exit:0', 'native': 'trap'}
        finding = {'seed': 4, 'outcome': 'diverged', 'groups': groups,
                   'results': {name: {'status': status} for name, status in statuses.items()}}
        stdout = io.StringIO()
        with patch.object(fuzz, 'check_seed', return_value=finding), patch.object(
                fuzz, 'minimize', return_value='small\n') as reduce, redirect_stdout(stdout):
            self.assertEqual(fuzz.run_cli(4, 1, 'elision', True, True, True), 1)
        reduce.assert_called_once_with(fuzz.GENERATORS['elision'](4), True, trials=32, expected=groups,
                                       expected_statuses=statuses, steps=200_000)
        entry = json.loads(stdout.getvalue())['entries'][0]
        self.assertEqual(entry['reproducer'], 'small\n')
        self.assertEqual(entry['groups'], groups)
        with patch.object(fuzz, 'check_seed', return_value={'outcome': 'agreed'}), patch.object(
                fuzz, 'minimize') as reduce, redirect_stdout(io.StringIO()):
            self.assertEqual(fuzz.run_cli(4, 1, 'mixed', False, True, True), 0)
        reduce.assert_not_called()

    def test_reduction_budget_and_replay_stability(self):
        results = {name: dict(status='exit:0', output=out)
                   for name, out in [('interpreter', b'a'), ('native', b'b')]}
        with patch.object(fuzz, 'execute', return_value=results) as run:
            self.assertEqual(fuzz.minimize('a\nb\nc\n', trials=1), 'a\nb\n')
            self.assertEqual(run.call_count, 3)  # original, one trial, final verification
            self.assertEqual(run.call_args_list[-1].args[0], 'a\nb\n')
            with self.assertRaisesRegex(ValueError, 'changed during replay'):
                fuzz.minimize('a\n', expected=[['native', 'interpreter']])

    def test_reducer_preserves_status_even_when_groups_match(self):
        original = {'interpreter': {'status': 'exit:0', 'output': b'a'},
                    'native': {'status': 'exit:0', 'output': b'b'}}
        for status in ('trap', 'exit:1'):
            changed = {**original, 'native': {'status': status, 'output': b'b'}}
            with self.subTest(status=status), patch.object(fuzz, 'execute', side_effect=[original, changed]):
                self.assertEqual(fuzz.minimize('a\nb\n', trials=1), 'a\nb\n')

    @patch.object(fuzz.shutil, 'which', return_value='/tool')
    def test_changed_status_on_replay_keeps_original_finding(self, _):
        original = {'interpreter': {'status': 'exit:0', 'output': b'a'},
                    'native': {'status': 'exit:0', 'output': b'b'}}
        replay = {**original, 'native': {'status': 'trap', 'output': b''}}
        stdout = io.StringIO()
        with patch.object(fuzz, 'execute', side_effect=[original, replay]), redirect_stdout(stdout):
            self.assertEqual(fuzz.run_cli(4, 1, 'mixed', False, True, True), 1)
        entry = json.loads(stdout.getvalue())['entries'][0]
        self.assertIn('changed during replay', entry['reduction_error'])
        self.assertEqual(entry['results']['native'], {'status': 'exit:0', 'output': 'b'})
        self.assertNotIn('reproducer', entry)

    @patch.object(fuzz.shutil, 'which', return_value='/tool')
    def test_unstable_replay_preserves_finding(self, _):
        finding = {'seed': 0, 'outcome': 'diverged', 'groups': [['native'], ['interpreter']],
                   'results': {'native': {'status': 'trap'}, 'interpreter': {'status': 'exit:0'}}}
        stdout = io.StringIO()
        with patch.object(fuzz, 'check_seed', return_value=finding), patch.object(
                fuzz, 'minimize', side_effect=ValueError('unstable')), redirect_stdout(stdout):
            self.assertEqual(fuzz.run_cli(0, 1, 'mixed', False, True, True), 1)
        entry = json.loads(stdout.getvalue())['entries'][0]
        self.assertEqual(entry['outcome'], 'diverged')
        self.assertEqual(entry['reduction_error'], 'unstable')
        self.assertIn('replay', entry)
