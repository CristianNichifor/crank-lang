import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.bench import benchmark_scalability as bench


class ScalabilityBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.verified = Path(cls.directory.name) / 'verified'
        # Real native/direct/clang compile + exact execution, at every selected
        # size and scenario, while the harness clock is forbidden.
        with patch.object(bench.time, 'perf_counter_ns', side_effect=AssertionError('clock read')):
            cls.manifest = bench.verify(cls.verified, sizes=('small', 'medium'), lines=40, modules=2)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_shape_and_independent_oracle(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            a = bench.generate_workload(root / 'a', lines=120, modules=3)
            b = bench.generate_workload(root / 'b', lines=120, modules=3)
            self.assertEqual(bench.inventory(root / 'a'), bench.inventory(root / 'b'))
            values = [int(line.rsplit(',', 1)[1].rstrip(') ')) % 97
                      for p in (root / 'a/bench').glob('worker*.crk')
                      for line in p.read_text().splitlines() if 'let token_' in line]
            self.assertEqual(a.expected, sum(values))
            before = bench.inventory(root / 'a/bench')
            bench.mutate(root / 'a', 'leaf-body')
            leaf = bench.inventory(root / 'a/bench')
            self.assertEqual([name for name in before if before[name] != leaf[name]], ['worker0.crk'])
            bench.mutate(root / 'a', 'public-interface')
            public = bench.inventory(root / 'a/bench')
            self.assertEqual(set(name for name in leaf if leaf[name] != public[name]), {'main.crk', 'worker0.crk'})
            self.assertEqual(a.expected, b.expected)

    def test_large_shape_has_one_generic_definition(self):
        with tempfile.TemporaryDirectory() as temp:
            workload = bench.generate_workload(Path(temp), 'large')
            sources = list((Path(temp) / 'bench').glob('*.crk'))
            self.assertEqual(workload.modules, 400)
            self.assertGreater(workload.lines, 99_000)
            self.assertLess(workload.lines, 102_000)
            self.assertEqual(sum(p.read_text().count('comptime T') for p in sources), 1)

    def test_real_engine_execution_and_native_reuse(self):
        self.assertEqual(self.manifest['phase'], 'verify')
        for workload in self.manifest['workloads'].values():
            cases = workload['scenarios']
            self.assertEqual(tuple(cases), bench.EDIT_SCENARIOS)
            self.assertEqual(cases['cold']['sources'], cases['unchanged']['sources'])
            self.assertNotEqual(cases['unchanged']['expected'], cases['leaf-body']['expected'])
            self.assertNotEqual(cases['leaf-body']['expected'], cases['public-interface']['expected'])
            for name, case in cases.items():
                self.assertEqual(tuple(case['engines']), bench.ENGINES)
                for engine in case['engines'].values():
                    self.assertEqual(engine['execution']['stdout'], case['expected'])
                    self.assertEqual(engine['execution']['status'], 0)
                    self.assertNotIn('build_ns', engine)
                reused = [unit['reused'] for unit in case['engines']['native']['cache_receipt']['units']]
                if name == 'cold':
                    self.assertFalse(any(reused))
                if name == 'unchanged':
                    self.assertTrue(all(reused))
        self.assertEqual(len(self.manifest['kernel']['engines']), 3)
        self.assertNotIn('performance.', bench.RUNNER)

    def test_same_path_rebuild_matches_every_verified_executable(self):
        config = {'name': 'small', 'requested_lines': 40, 'modules': 2}
        with tempfile.TemporaryDirectory() as temp, patch.object(
                bench.time, 'perf_counter_ns', side_effect=AssertionError('clock read')):
            root = Path(temp)
            working = root / 'work'
            baseline = bench.sequence(working, root / 'baseline', config, timed=False)
            immutable = bench.inventory(root / 'baseline')
            # Rebuild twice: each cold step removes the previous scenario's
            # cache and uses exactly the original source/output paths.
            for round_number in range(2):
                replay = bench.sequence(working, root / f'replay-{round_number}',
                                        config, timed=False, reference=baseline)
                self.assertEqual(bench.inventory(root / 'baseline'), immutable)
                for scenario in bench.EDIT_SCENARIOS:
                    original = baseline['scenarios'][scenario]
                    repeated = replay['scenarios'][scenario]
                    self.assertEqual(original['sources'], repeated['sources'])
                    for engine in bench.ENGINES:
                        old = original['engines'][engine]
                        new = repeated['engines'][engine]
                        artifact = bench.PROGRAM if engine == 'native' else 'module.wasm'
                        self.assertEqual(old['build']['command'], new['build']['command'])
                        self.assertEqual(old['artifacts'][artifact], new['artifacts'][artifact])
                        self.assertEqual(new['execution']['stdout'], repeated['expected'])
                        self.assertNotIn('build_ns', new)
            # A different verified executable must fail before execution, and
            # retain the newly built artifact as evidence instead of accepting
            # stdout alone as proof of the verified binary's identity.
            corrupted = copy.deepcopy(baseline)
            corrupted['scenarios']['cold']['engines']['native']['artifacts'][bench.PROGRAM] = '0' * 64
            with patch.object(bench, 'run_artifact', wraps=bench.run_artifact) as execute:
                with self.assertRaisesRegex(ValueError, 'executable differs'):
                    bench.sequence(working, root / 'rejected', config,
                                   timed=False, reference=corrupted)
                execute.assert_not_called()
            self.assertTrue((root / 'rejected/cold/native' / bench.PROGRAM).exists())
            self.assertEqual(bench.inventory(root / 'baseline'), immutable)

    def test_successful_evidence_cannot_be_overwritten(self):
        original = (self.verified / 'verification.json').read_bytes()
        with self.assertRaisesRegex(ValueError, 'must be empty'):
            bench.verify(self.verified, lines=40, modules=2)
        self.assertEqual(original, (self.verified / 'verification.json').read_bytes())

    def test_invalid_source_retains_diagnostic_evidence(self):
        original = bench.generate_workload
        def invalid(*args, **kwargs):
            workload = original(*args, **kwargs)
            workload.source.write_text('fn main() { missing() }\n')
            return workload
        with tempfile.TemporaryDirectory() as temp, patch.object(bench, 'generate_workload', invalid):
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, 'command failed'):
                bench.verify(root, sizes=('small',), lines=40, modules=2)
            evidence = json.loads((root / 'small/verified/cold/result.json').read_text())
            self.assertNotEqual(evidence['engines']['native']['build']['status'], 0)
            self.assertIn('error[', evidence['engines']['native']['build']['stderr'])
            manifest = json.loads((root / 'verification.json').read_text())
            self.assertEqual(manifest['phase'], 'incomplete')
            self.assertIn('command failed', manifest['error']['message'])

    def test_wrong_output_is_rejected_and_retained(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(bench, 'run_artifact', return_value={'status': 0, 'stdout': 'wrong\n'}):
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, 'wrong execution'):
                bench.verify(root, sizes=('small',), lines=40, modules=2)
            evidence = json.loads((root / 'small/verified/cold/result.json').read_text())
            self.assertEqual(evidence['engines']['native']['execution']['stdout'], 'wrong\n')

    def test_node_process_failure_and_invalid_protocol_preserve_diagnostics(self):
        for status, stdout in ((9, 'partial output'), (0, 'not json'), (0, '{}')):
            record = {'command': ['node', 'verify.mjs'], 'status': status,
                      'stdout': stdout, 'stderr': 'runner diagnostic'}
            with patch.object(bench, 'command', return_value=record):
                result = bench.run_artifact('direct', Path('/tmp/work/artifacts/direct'))
            self.assertNotEqual(result['status'], 0)
            self.assertEqual(result['runner'], record)
            self.assertEqual(result['stderr'], 'runner diagnostic')

    def test_measurement_guards_run_before_clocks(self):
        with patch.object(bench.time, 'perf_counter_ns', side_effect=AssertionError('clock read')):
            with self.assertRaisesRegex(ValueError, 'three'):
                bench.measure(self.verified, samples=2)
            # Current development checkout is intentionally uncommitted.
            with patch.object(bench, 'command', return_value={'status': 0, 'stdout': ' M compiler.py', 'stderr': ''}):
                with self.assertRaisesRegex(ValueError, 'clean committed'):
                    bench.measure(self.verified)

    def test_measurement_rejects_source_artifact_and_tool_drift(self):
        clean = {'status': 0, 'stdout': '', 'stderr': ''}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'copy'
            shutil.copytree(self.verified, root)
            with patch.object(bench, 'command', return_value=clean), patch.object(bench, 'pins', return_value={'changed': True}):
                with self.assertRaisesRegex(ValueError, 'compiler/tool drift'):
                    bench.measure(root)
            for relative in ('small/work/bench/main.crk', f'small/verified/cold/native/{bench.PROGRAM}'):
                target = root / relative
                original = target.read_bytes()
                target.write_bytes(original + b'changed')
                with patch.object(bench, 'command', return_value=clean), patch.object(bench, 'pins', return_value=self.manifest['pins']):
                    with self.assertRaisesRegex(ValueError, 'source/artifact/evidence drift'):
                        bench.measure(root)
                target.write_bytes(original)


if __name__ == '__main__':
    unittest.main()
