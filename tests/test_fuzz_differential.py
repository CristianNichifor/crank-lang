"""Deterministic seed set for the differential fuzzer (fuzz_differential.py).

Each seed's program must print the same bytes and reach the same outcome
(success or trap) on the interpreter, native C, Clang Wasm and Direct Wasm.
The longer run is `python3 tools/checks/fuzz_differential.py --seeds 0:500 --jobs 4`.
"""
import base64
from contextlib import redirect_stdout
import io
import os
import json
import shlex
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.checks import fuzz_differential as fuzz  # noqa: E402

SEEDS = range(8)
STREAM_PROGRAM = Path(__file__).parent / 'fixtures' / 'host-stream-read.crk'


class NativeStatusTests(unittest.TestCase):
    def test_windows_traps_and_unrelated_exceptions(self):
        report = b"note\r\nmain.crk:2:5: error[R004]: Index out of bounds\r\n"
        with patch.object(sys, 'platform', 'win32'):
            for code in (0xC000001D, 0x80000003):
                self.assertEqual(fuzz.native_status(code, report, False), 'trap')
                self.assertEqual(fuzz.native_status(code, b'', False), f'exit:{code}')
                self.assertEqual(fuzz.native_status(code, report + b'other error\n', False), f'exit:{code}')
                self.assertEqual(fuzz.native_status(code, b'', True), 'trap')
            for code in (0, 1, 0xC0000005, 0xC0000135):
                for release in (False, True):
                    self.assertEqual(fuzz.native_status(code, report, release), f'exit:{code}')


class GeneratorTests(unittest.TestCase):
    def test_generation_is_deterministic(self):
        for seed in SEEDS:
            self.assertEqual(fuzz.generate(seed), fuzz.generate(seed))

    def test_generation_does_not_depend_on_the_hash_seed(self):
        script = ("import sys; from tools.checks import fuzz_differential as f; "
                  "sys.stdout.write(''.join(g(s) for g in f.GENERATORS.values() for s in range(60)))")
        programs = [subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True,
                                   cwd=Path(__file__).resolve().parents[1], env={**os.environ, "PYTHONHASHSEED": seed}).stdout
                    for seed in ("1", "2")]
        self.assertGreater(len(programs[0]), 1000)
        self.assertEqual(*programs)

    def test_generated_programs_check(self):
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as temp:
            for seed in range(60):
                path = Path(temp) / f'{seed}.crk'
                path.write_text(fuzz.generate(seed))
                checked(path)

    def test_elision_programs_check(self):
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as temp:
            for seed in range(40):
                self.assertEqual(fuzz.generate_elision(seed), fuzz.generate_elision(seed))
                path = Path(temp) / f'{seed}.crk'
                path.write_text(fuzz.generate_elision(seed))
                checked(path)

    def test_elision_programs_end_with_at_most_one_predicted_trap(self):
        for seed in range(40):
            generator = fuzz.ElisionGen(seed)
            lines = generator.program().splitlines()
            risky = {line for traps, line in generator.calls if traps}
            trapping = [index for index, line in enumerate(lines) if line in risky]
            with self.subTest(seed=seed):
                self.assertLessEqual(len(trapping), 1)
                if trapping:
                    self.assertEqual(trapping[0], len(lines) - 2)


class MutationTests(unittest.TestCase):
    def test_seeded_mutations_preserve_bounds_and_start_with_original(self):
        cases = list(fuzz.mutate_inputs(b'abc', 5, 9))
        self.assertEqual(cases, [b'abc', b'arc', b'bc', b'ab\x80c', b'a\x7fc', b'ab#'])
        self.assertEqual(cases[:3], list(fuzz.mutate_inputs(b'abc', 2, 9)))
        for original in (b'', b'\xff', bytes(65535), bytes(65536)):
            with self.subTest(length=len(original)):
                cases = fuzz.mutate_inputs(original, 100, (1 << 64) - 1)
                self.assertEqual(next(cases), original)
                sizes = [len(case) for case in cases if case != original]
                self.assertEqual(len(sizes), 100)
                self.assertLessEqual(max(sizes), 65536)

    def test_invalid_campaign_limits_fail_before_compilation(self):
        with patch('tools.checks.conformance.checked') as compile_program:
            for count, seed in [(-1, 0), (101, 0), (1, -1), (1, 1 << 64)]:
                with self.subTest(count=count, seed=seed), self.assertRaises(ValueError):
                    fuzz.replay(STREAM_PROGRAM, None, False, mutations=count, mutation_seed=seed)
            compile_program.assert_not_called()

    def test_campaign_preserves_input_for_first_failure_and_replays_exact_bytes(self):
        def execute(typed, folder, release, data, **options):
            return {'interpreter': {'status': 'exit:0', 'output': data},
                    'native': {'status': 'exit:0', 'output': data.replace(b'\x80', b'\xff')}}

        with tempfile.TemporaryDirectory() as temp, patch.object(fuzz, 'execute_checked', side_effect=execute) as run:
            source = Path(temp) / 'seed.bin'
            source.write_bytes(b'abc')
            report = fuzz.replay(STREAM_PROGRAM, source, True, mutations=20, mutation_seed=9, reduce_failure=False)
            self.assertEqual(report['outcome'], 'diverged')
            self.assertEqual((report['case'], report['agreed']), (3, 3))
            self.assertEqual([call.kwargs['reuse_build'] for call in run.call_args_list], [False, True, True, True])
            self.assertFalse(run.call_args.args[1].exists())
            self.assertEqual(source.read_bytes(), b'abc')
            case = Path(temp) / 'failed.bin'
            case.write_bytes(base64.b64decode(report['input_base64'], validate=True))
            self.assertEqual(case.read_bytes(), b'ab\x80c')
            replay = fuzz.replay(STREAM_PROGRAM, case, report['release'])
            self.assertEqual(replay['results'], report['results'])

    def test_campaign_keeps_empty_baseline_on_budget_failure(self):
        with patch.object(fuzz, 'execute_checked', side_effect=fuzz.Inconclusive('step budget')) as run:
            report = fuzz.replay(STREAM_PROGRAM, None, False, mutations=100)
        self.assertEqual(report['outcome'], 'inconclusive')
        self.assertEqual(report['detail'], 'step budget')
        self.assertEqual(report['case'], 0)
        self.assertEqual(report['input_base64'], '')
        run.assert_called_once()


class InputReductionTests(unittest.TestCase):
    @staticmethod
    def results(data, status='exit:0'):
        return {'interpreter': {'status': 'exit:0', 'output': data},
                'native': {'status': status, 'output': data.replace(b'\x80', b'\xff')}}

    def test_campaign_automatically_reduces_successful_output_difference_unless_disabled(self):
        def execute(typed, folder, release, data, **options):
            return self.results(data)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'seed.bin'
            path.write_bytes(b'abc')
            args = ['--replay', str(STREAM_PROGRAM), '--input', str(path), '--mutations', '10', '--mutation-seed', '9']
            for flags in ([], ['--no-minimize']):
                stdout = io.StringIO()
                with self.subTest(flags=flags), patch.object(fuzz.shutil, 'which', return_value='/tool'), \
                        patch.object(fuzz, 'execute_checked', side_effect=execute) as run, redirect_stdout(stdout):
                    self.assertEqual(fuzz.main(args + flags), 1)
                    report = json.loads(stdout.getvalue())
                    self.assertEqual(report['case'], 3)
                    self.assertEqual(base64.b64decode(report['input_base64']), b'ab\x80c')
                    self.assertEqual('--no-minimize' in shlex.split(report['replay']), bool(flags))
                    if flags:
                        self.assertEqual(run.call_count, 4)
                        self.assertNotIn('trial_limit', report)
                        self.assertNotIn('minimized_input_base64', report)
                    else:
                        self.assertEqual(base64.b64decode(report['minimized_input_base64']), b'\x80')
                        self.assertEqual(report['trial_limit'], 32)
                        self.assertLessEqual(report['reduction_trials'], 32)
                        self.assertEqual(run.call_count, 4 + report['reduction_trials'] + 2)
                        self.assertTrue(all(call.kwargs['reuse_build'] for call in run.call_args_list[1:]))

    def test_single_replay_and_empty_campaign_inputs_get_no_automatic_trials(self):
        for mutations, status in ((0, 'exit:0'), (1, 'exit:1')):
            with self.subTest(mutations=mutations), patch.object(
                    fuzz, 'execute_checked', return_value=self.results(b'\x80', status=status)) as run:
                report = fuzz.replay(STREAM_PROGRAM, None, False, mutations=mutations)
                self.assertEqual(report['outcome'], 'diverged')
                self.assertNotIn('minimized_input_base64', report)
                self.assertNotIn('trial_limit', report)
                run.assert_called_once()

    def test_cli_reduces_first_divergent_mutation_and_retains_original(self):
        def execute(typed, folder, release, data, **options):
            return self.results(data)

        with tempfile.TemporaryDirectory() as temp, patch.object(fuzz, 'execute_checked', side_effect=execute) as run:
            source = Path(temp) / 'seed.bin'
            source.write_bytes(b'abc')
            stdout = io.StringIO()
            with patch.object(fuzz.shutil, 'which', return_value='/tool'), redirect_stdout(stdout):
                code = fuzz.main(['--replay', str(STREAM_PROGRAM), '--input', str(source), '--release',
                                  '--mutations', '10', '--mutation-seed', '9', '--minimize', '--steps', '345678'])
            self.assertEqual(code, 1)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report['outcome'], 'diverged')
            self.assertEqual((report['case'], report['agreed']), (3, 3))
            self.assertEqual(base64.b64decode(report['input_base64']), b'ab\x80c')
            self.assertEqual(base64.b64decode(report['minimized_input_base64']), b'\x80')
            self.assertEqual(report['minimized_input_bytes'], 1)
            self.assertEqual(source.read_bytes(), b'abc')
            self.assertEqual(run.call_count, 4 + report['reduction_trials'] + 2)
            self.assertTrue(all(call.kwargs['reuse_build'] for call in run.call_args_list[1:]))
            self.assertTrue(all(call.args[2] for call in run.call_args_list))
            self.assertTrue(all(call.kwargs['steps'] == 345678 for call in run.call_args_list))
            self.assertEqual(report['steps'], 345678)
            command = shlex.split(report['replay'])
            for option, value in [('--input', str(source)), ('--mutations', '10'), ('--mutation-seed', '9'),
                                  ('--steps', '345678')]:
                self.assertEqual(command[command.index(option) + 1], value)
            self.assertIn('--release', command)
            self.assertIn('--minimize', command)

    def test_cli_stops_after_one_failed_deletion_and_records_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'seed.bin'
            path.write_bytes(b'abc\x80')
            stdout = io.StringIO()
            with patch.object(fuzz.shutil, 'which', return_value='/tool'), redirect_stdout(stdout), \
                    patch.object(fuzz, 'execute_checked', side_effect=[
                        self.results(path.read_bytes()), self.results(path.read_bytes()), self.results(b'')
                    ]) as run:
                code = fuzz.main(['--replay', str(STREAM_PROGRAM), '--input', str(path),
                                  '--minimize', '--trials', '1'])
            self.assertEqual(code, 1)
            report = json.loads(stdout.getvalue())
            self.assertEqual((report['trial_limit'], report['reduction_trials']), (1, 1))
            self.assertEqual(report['minimized_input_base64'], report['input_base64'])
            self.assertEqual([call.args[3] for call in run.call_args_list], [path.read_bytes()] * 2 + [b''])
            self.assertIn('--minimize --trials 1', report['replay'])

    def test_rejects_status_change_even_with_matching_groups(self):
        initial = self.results(b'\x80')
        trap = self.results(b'', status='trap')
        self.assertEqual(fuzz.divergence(initial), fuzz.divergence(trap))
        with tempfile.TemporaryDirectory() as temp, patch.object(fuzz, 'execute_checked',
                                                                side_effect=[initial, initial, trap]):
            path = Path(temp) / 'one.bin'
            path.write_bytes(b'\x80')
            report = fuzz.replay(STREAM_PROGRAM, path, False, reduce_failure=True)
        self.assertEqual(report['minimized_input_bytes'], 1)
        self.assertEqual(report['minimized_input_base64'], report['input_base64'])

    def test_unstable_or_inconclusive_reduction_cannot_hide_original(self):
        initial = self.results(b'\x80')
        agreement = self.results(b'')
        for attempts in ([agreement], [initial, initial, agreement], [initial, fuzz.Inconclusive('step budget')]):
            with self.subTest(attempts=attempts), patch.object(fuzz, 'execute_checked',
                                                               side_effect=[initial, *attempts]):
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / 'one.bin'
                    path.write_bytes(b'\x80')
                    report = fuzz.replay(STREAM_PROGRAM, path, False, reduce_failure=True)
                self.assertEqual(report['outcome'], 'diverged')
                self.assertEqual(base64.b64decode(report['input_base64']), b'\x80')
                self.assertIn('reduction_error', report)
                self.assertNotIn('minimized_input_base64', report)

    def test_framed_output_difference_keeps_both_ends_within_budget(self):
        original = b'AB' + bytes(65532) + b'YZ'
        seen = []

        def run(data):
            seen.append(data)
            # Keeping just one byte at each end gives a different status.
            if data == b'AZ':
                return self.results(b'\x80', status='exit:1')
            return self.results(b'\x80' if data.startswith(b'AB') and data.endswith(b'YZ') else b'')

        expected = fuzz.signature(self.results(b'\x80'))
        for _ in range(2):
            seen.clear()
            self.assertEqual(fuzz.minimize_input(original, expected, run, trials=5), (b'ABYZ', 5))
            self.assertEqual(seen, [original, b'', original[32768:], original[:32768], b'AZ', b'ABYZ', b'ABYZ'])
        seen.clear()
        self.assertEqual(fuzz.minimize_input(original, expected, run, trials=4), (original, 4))
        self.assertEqual(seen[-1], b'AZ')

    def test_middle_deletion_must_survive_final_verification(self):
        original = b'begin-end'
        seen = []

        def run(data):
            seen.append(data)
            return self.results(b'\x80' if data == original or data == b'bd' and seen.count(data) == 1 else b'')

        with self.assertRaisesRegex(ValueError, 'divergence changed after reduction'):
            fuzz.minimize_input(original, fuzz.signature(self.results(b'\x80')), run, trials=5)
        self.assertEqual(seen[-2:], [b'bd', b'bd'])

    def test_empty_input_and_reduction_budget(self):
        original = b'\x80' * 65536
        expected = fuzz.signature(self.results(original))
        seen = []

        def run(data):
            seen.append(len(data))
            return self.results(data if data == original else b'')

        self.assertEqual(fuzz.minimize_input(original, expected, run), (original, 32))
        self.assertEqual(len(seen), 33)

        def always(data):
            return self.results(b'\x80')

        self.assertEqual(fuzz.minimize_input(original, expected, always), (b'', 1))
        self.assertEqual(fuzz.minimize_input(b'', expected, always), (b'', 0))

    def test_agreement_needs_no_extra_runs(self):
        with patch.object(fuzz, 'execute_checked', return_value=self.results(b'')) as run:
            report = fuzz.replay(STREAM_PROGRAM, None, False, reduce_failure=True)
        run.assert_called_once()
        self.assertEqual(report['outcome'], 'agreed')
        self.assertNotIn('minimized_input_base64', report)


class StepLimitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.case = Path(folder.name) / 'finding.json'
        self.seed = self.case.with_name('seed.bin')
        self.seed.write_bytes(bytes(range(256)) * 4)

    def test_real_budget_exhaustion_shrinks_and_replays_without_a_build(self):
        with patch('crank_lang.backends.c.backend.build') as build:
            report = fuzz.replay(STREAM_PROGRAM, self.seed, True, steps=500, mutations=3,
                                 reduce_failure=True, trials=12)
            self.assertEqual(report['outcome'], 'inconclusive')
            self.assertEqual(report['case'], 0)
            self.assertLessEqual(report['reduction_trials'], 12)
            self.assertLess(report['minimized_input_bytes'], report['input_bytes'])
            self.assertGreater(report['minimized_input_bytes'], 0)
            self.assertEqual(base64.b64decode(report['input_base64']), self.seed.read_bytes())
            self.case.write_text(json.dumps(report))
            for reduced in (True, False):
                entry = fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case, reduced=reduced)
                self.assertTrue(entry['reproduced'])
                self.assertTrue(entry['release'])
                self.assertEqual(entry['steps'], 500)
                self.assertNotIn('exact_match', entry)
            report['step_limit_site']['line'] += 1
            self.case.write_text(json.dumps(report))
            changed = fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case)
            self.assertFalse(changed['reproduced'])
            build.assert_not_called()

    def test_rejects_malformed_sites_and_does_not_reduce_recursion_failures(self):
        report = fuzz.replay(STREAM_PROGRAM, self.seed, False, steps=1)
        with patch.object(fuzz, 'execute_checked', side_effect=fuzz.Inconclusive('host recursion limit')) as run:
            site = report['step_limit_site']
            for bad in (None, {}, dict(site, line=True), dict(site, column=0), dict(site, file=3)):
                self.case.write_text(json.dumps(dict(report, step_limit_site=bad)))
                with self.assertRaisesRegex(ValueError, 'step limit site'):
                    fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case)
            run.assert_not_called()
            self.case.write_text(json.dumps(report))
            entry = fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case, reduce_failure=True)
            self.assertFalse(entry['reproduced'])
            self.assertNotIn('minimized_input_base64', entry)
            self.assertNotIn('step_limit_site', entry)


class SavedCaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.case = Path(folder.name) / 'finding.json'
        self.data = b'\x00\x80\xff'
        self.results = {name: {'status': 'exit:0', 'output': self.data}
                        for name in ('interpreter', 'native', 'clang-wasm', 'direct-wasm')}
        self.results['native']['output'] = b'other'
        # The recorded path is metadata. Only --replay selects executable code.
        self.report = fuzz.replay_report(self.case.parent / 'absent.crk', True, self.data, self.results, steps=321000)
        self.case.write_text(json.dumps(self.report))

    def test_exact_reproduction_uses_explicit_program_and_saved_mode(self):
        stdout = io.StringIO()
        with patch.object(fuzz.shutil, 'which', return_value='/tool'), redirect_stdout(stdout), \
                patch.object(fuzz, 'execute_checked', return_value=self.results) as run:
            code = fuzz.main(['--replay', str(STREAM_PROGRAM), '--case', str(self.case)])
        self.assertEqual(code, 1)
        entry = json.loads(stdout.getvalue())
        self.assertTrue(entry['exact_match'])
        self.assertTrue(entry['reproduced'])
        self.assertEqual(entry['program'], str(STREAM_PROGRAM))
        self.assertEqual(run.call_args.args[2:], (True, self.data))
        self.assertEqual(run.call_args.kwargs['steps'], 321000)
        self.assertIn('--steps 321000', entry['replay'])
        run.assert_called_once()

    def test_legacy_report_restores_default_budget(self):
        del self.report['steps']
        self.case.write_text(json.dumps(self.report))
        with patch.object(fuzz, 'execute_checked', return_value=self.results) as run:
            entry = fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case)
        self.assertEqual(entry['steps'], 200_000)
        self.assertEqual(run.call_args.kwargs['steps'], 200_000)

    def test_same_groups_with_different_output_are_not_an_exact_match(self):
        changed = {**self.results, 'native': {'status': 'exit:0', 'output': b'different'}}
        with patch.object(fuzz, 'execute_checked', return_value=changed):
            entry = fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case)
        self.assertTrue(entry['reproduced'])
        self.assertFalse(entry['exact_match'])

    def test_reduced_zero_byte_input_compares_status_and_groups_only(self):
        self.report.update(minimized_input_bytes=0, minimized_input_base64='')
        self.case.write_text(json.dumps(self.report))
        for status in ('exit:0', 'trap'):
            current = {**self.results, 'native': {'status': status, 'output': b''}}
            with self.subTest(status=status), patch.object(fuzz, 'execute_checked', return_value=current) as run:
                entry = fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case, reduced=True)
                self.assertEqual(run.call_args.args[-1], b'')
                self.assertEqual(entry['reproduced'], status == 'exit:0')
                self.assertNotIn('exact_match', entry)

    def test_invalid_reports_fail_before_execution(self):
        changes = [{'release': 'false'}, {'input_base64': '!!'}, {'input_bytes': 0},
                   {'input_base64': base64.b64encode(bytes(65537)).decode(), 'input_bytes': 65537},
                   {'outcome': 'agreed'}, {'results': {}}, {'groups': []}, {'steps': True}, {'steps': 0}]
        with patch.object(fuzz, 'execute_checked') as run:
            for index, fields in enumerate(changes):
                self.case.write_text(json.dumps({**self.report, **fields}))
                with self.subTest(index=index), self.assertRaises(ValueError):
                    fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case)
            self.case.write_bytes(bytes(2 * 1024 * 1024 + 1))
            with self.assertRaisesRegex(ValueError, '2 MiB'):
                fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case)
            run.assert_not_called()

    def test_refuses_conflicts_and_rechecks_project_permissions(self):
        self.report['release'] = False
        self.case.write_text(json.dumps(self.report))
        with patch.object(fuzz, 'execute_checked') as run:
            with self.assertRaisesRegex(ValueError, 'debug'):
                fuzz.replay(STREAM_PROGRAM, None, True, case_path=self.case)
            with self.assertRaisesRegex(ValueError, '--steps conflicts'):
                fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case, steps=320000)
            with self.assertRaisesRegex(ValueError, 'minimized_input_base64'):
                fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case, reduced=True)
            with self.assertRaisesRegex(ValueError, 'mutations'):
                fuzz.replay(STREAM_PROGRAM, None, False, case_path=self.case, mutations=1)
            with self.assertRaisesRegex(ValueError, 'standard streams only'):
                fuzz.replay(STREAM_PROGRAM.with_name('host-read-arena.crk'), None, False, case_path=self.case)
            run.assert_not_called()


class ReplayTests(unittest.TestCase):
    def test_replay_respects_project_permissions_before_execution(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(fuzz, 'execute_checked') as execute:
            root = Path(temp)
            (root / 'crank.toml').write_text('[permissions]\nproject = []\n')
            program = root / 'main.crk'
            program.write_text('fn main() { print(1) }\n')
            from crank_lang.frontend.frontend import Fault
            for count, reduce in ((0, False), (2, False), (2, True)):
                with self.subTest(mutations=count, reduce=reduce), self.assertRaises(Fault) as denied:
                    fuzz.replay(program, None, False, mutations=count, reduce_failure=reduce)
                self.assertEqual(denied.exception.diagnostic.code, 'E410')
            execute.assert_not_called()

    def test_replay_refuses_file_access_and_large_inputs_before_execution(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(fuzz, 'execute_checked') as execute:
            fixtures = Path(__file__).parent / 'fixtures'
            with self.assertRaisesRegex(ValueError, 'standard streams only.*files'):
                fuzz.replay(fixtures / 'host-read-arena.crk', None, False)
            path = Path(temp) / 'large.bin'
            path.write_bytes(bytes(65537))
            with self.assertRaisesRegex(ValueError, 'exceeds 65536'):
                fuzz.replay(fixtures / 'host-streams.crk', path, False)
            execute.assert_not_called()

    def test_replay_reports_byte_divergence_and_cleans_build_directory(self):
        results = {name: {'status': 'exit:0', 'output': data}
                   for name, data in [('interpreter', b'\xfe'), ('native', b'\xff')]}
        with patch.object(fuzz, 'execute_checked', return_value=results) as execute:
            entry = fuzz.replay(Path(__file__).parent / 'fixtures' / 'host-streams.crk', None, False)
        self.assertEqual(entry['outcome'], 'diverged')
        self.assertEqual(entry['groups'], [['interpreter'], ['native']])
        self.assertEqual(execute.call_args.args[-1], b'')
        self.assertFalse(execute.call_args.args[1].exists())


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
class SeedSetDifferentialTests(unittest.TestCase):
    def test_feature_pairs_match_their_models(self):
        from tools.checks import feature_programs as cases
        backends = ['interpreter', 'release', 'clang-wasm', 'direct-wasm']
        if sys.platform != 'win32':
            backends.append('native')  # POSIX sanitizer build
        for family, seeds in cases.CROSS_FEATURE_SEEDS.items():
            for seed in seeds:
                with self.subTest(family=family, seed=seed):
                    case = cases.FAMILIES[family](seed)
                    self.assertIsNone(cases.compare(case, backends))


    def test_saved_divergence_now_agrees_on_all_backends(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'finding.json'
            data = b'ab\x80c'
            previous = {name: {'status': 'exit:1', 'output': data}
                        for name in ('interpreter', 'native', 'clang-wasm', 'direct-wasm')}
            previous['native']['status'] = 'trap'
            path.write_text(json.dumps(fuzz.replay_report(STREAM_PROGRAM, False, data, previous)))
            result = subprocess.run([sys.executable, fuzz.__file__, '--replay', STREAM_PROGRAM.resolve(),
                                     '--case', path], cwd=temp, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            report = json.loads(result.stdout)
            self.assertEqual(report['outcome'], 'agreed')
            self.assertFalse(report['reproduced'])
            self.assertFalse(report['exact_match'])
            self.assertEqual(report['input_bytes'], len(data))
            for backend in report['results'].values():
                self.assertEqual(base64.b64decode(backend['stdout_base64']), data + b'2\nstream is not readable\n')

    def test_mutation_campaign_on_all_four_backends(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'input.bin'
            path.write_bytes(b'abc')
            result = subprocess.run([sys.executable, fuzz.ROOT / 'crank', 'fuzz', '--replay', STREAM_PROGRAM.resolve(),
                                     '--input', path, '--mutations', '4', '--mutation-seed', '9', '--steps', '300000'],
                                    cwd=temp, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            report = json.loads(result.stdout)
            self.assertEqual(report['outcome'], 'agreed')
            self.assertEqual(report['agreed'], 5)
            self.assertEqual(report['mutation_seed'], 9)
            self.assertEqual(report['steps'], 300_000)
            self.assertEqual(list(Path(temp).iterdir()), [path])

    def test_replay_binary_input_on_all_four_backends(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'case.bin'
            data = b'\x00\xff\x80abc\n'
            path.write_bytes(data)
            program = Path(__file__).parent / 'fixtures' / 'host-streams.crk'
            result = subprocess.run([sys.executable, fuzz.__file__, '--replay', program.resolve(),
                                     '--input', path, '--release'], cwd=temp, capture_output=True,
                                    text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            report = json.loads(result.stdout)
            self.assertTrue(report['release'])
            self.assertEqual(report['outcome'], 'agreed')
            self.assertEqual(set(report['results']), {'interpreter', 'native', 'clang-wasm', 'direct-wasm'})
            for entry in report['results'].values():
                self.assertEqual(entry['status'], 'exit:0')
                self.assertEqual(base64.b64decode(entry['stdout_base64']), data + b'out\n')
            self.assertEqual(list(Path(temp).iterdir()), [path])

    def test_replay_preserves_partial_reads_and_unhandled_error(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'case.bin'
            path.write_bytes(b'1234567')
            program = Path(__file__).parent / 'fixtures' / 'host-stream-read.crk'
            report = fuzz.replay(program, path, False)
            self.assertEqual(report['outcome'], 'agreed', report)
            result = report['results']['interpreter']
            self.assertEqual(result['status'], 'exit:1')
            self.assertEqual(base64.b64decode(result['stdout_base64']), b'12345673\nstream is not readable\n')

    def test_fuzz_cli_smoke(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run([sys.executable, root / 'crank', 'fuzz', '--seed', '0', '--json'],
                                    cwd=temp, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            report = json.loads(result.stdout)
            self.assertTrue(report['ok'])
            self.assertEqual(report['entries'][0]['seed'], 0)
            self.assertEqual(report['entries'][0]['outcome'], 'agreed')
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_seed_set_agrees_across_backends(self):
        entries = [fuzz.check_seed(seed) for seed in SEEDS]
        for entry in entries:
            with self.subTest(seed=entry['seed']):
                self.assertEqual(entry['outcome'], 'agreed', entry)
        statuses = {entry['status'] for entry in entries}
        self.assertIn('exit:0', statuses)
        self.assertIn('trap', statuses)

    def test_elision_seed_set_agrees_across_backends(self):
        entries = [fuzz.check_seed(seed, profile='elision') for seed in SEEDS]
        for entry in entries:
            with self.subTest(seed=entry['seed']):
                self.assertEqual(entry['outcome'], 'agreed', entry)
        self.assertIn('trap', {entry['status'] for entry in entries})

    def test_simd_all_shapes_agree_without_traps(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                entry = fuzz.check_seed(seed, profile='simd')
                self.assertEqual(entry['outcome'], 'agreed', entry)
                self.assertEqual(entry['status'], 'exit:0')

    def test_native_keeps_output_printed_before_a_trap(self):
        source = 'fn main() {\n    print(375)\n    let x: i32 = 2147483647\n    print(x + 1)\n}\n'
        for release in (False, True):
            with self.subTest(release=release), tempfile.TemporaryDirectory() as temp:
                results = fuzz.execute(source, temp, release)
                self.assertIsNone(fuzz.divergence(results), results)
                self.assertEqual(results['native'], {'status': 'trap', 'output': b'375\n'})


if __name__ == '__main__':
    unittest.main()
