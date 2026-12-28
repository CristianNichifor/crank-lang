"""Both port workloads use the complete program comparison and its validation gate."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

from tools.bench import benchmark_competitor_ports as ports
from tools.bench import benchmark_programs as programs


WORKLOADS = ('hash-mix', 'split-once')
NATIVE = ('unified-release', 'c', 'rust', 'go', 'zig', 'blood', 'goose')
WASM = ('clang-wasm', 'direct-wasm')
ROUNDS = {'small': 41, 'medium': 41, 'large': 21}
TOOLS = {name: name for name in ('clang', 'rustc', 'go', 'zig', 'blood', 'goose', 'node')}


class CompetitorPortsTests(unittest.TestCase):
    def setUp(self):
        self.dest = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch('sys.argv', ['ports', '--output', str(self.dest), '--require-complete',
                                            '--blood', 'blood', '--goose', 'goose']))
        self.enterContext(patch('sys.stdout', new_callable=io.StringIO))
        self.which = self.enterContext(patch.object(ports.shutil, 'which', return_value='zig'))

    def test_builds_use_the_executables_checked_by_the_runner(self):
        for name in WORKLOADS:
            dest = self.dest / name
            commands = programs.build_commands(name, dest, TOOLS)
            self.assertCountEqual(commands, (*NATIVE, *WASM, 'unified-debug'))
            self.assertIn('crank_' + name.replace('-', '_') + '.main', commands['blood'])
            self.assertIn('--release', commands['blood'])
            for key in ('c', 'rust', 'go', 'blood', 'goose'):
                args = commands[key]
                self.assertEqual(args[args.index('-o') + 1], str(programs.artifact(dest, key)))
            self.assertIn('-femit-bin=' + str(programs.artifact(dest, 'zig')), commands['zig'])

    def test_missing_zig_stops_before_validation(self):
        self.which.return_value = None
        with patch.object(programs, 'run') as run, patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaises(SystemExit):
                ports.main()
            run.assert_not_called()

    def test_validation_failure_stops_before_measurement(self):
        with patch.object(programs, 'run', side_effect=ValueError('bad status')) as run:
            with self.assertRaisesRegex(ValueError, 'bad status'):
                ports.main()
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args, ('validate', self.dest, 5, WORKLOADS))

    def mock_report(self):
        def execute(dest, runner, case, tools):
            metrics = {'process_ms': 2.5}
            if runner in WASM:
                metrics.update(node_start_to_entry_ms=0.1, adapter_load_and_read_ms=0.2,
                               compile_ms=0.3, instantiate_ms=0.4, guest_ms=1.5)
            return {}, metrics

        report = {'complete': True, 'native_rounds': ROUNDS, 'samples': 5, 'workloads': {}, 'inputs': {}}
        with (patch.object(programs, 'execute', execute), patch.object(programs, 'BOOTSTRAP', 20),
              patch.object(programs, 'hash_mix_output', return_value=b'ok'),
              patch.object(programs, 'frontend'), patch.object(programs, 'compile_program', return_value=3.5),
              patch.object(programs, 'measure', return_value=programs.summarize([0.5] * 5))):
            for name in WORKLOADS:
                cases = programs.GENERATORS[name]()
                report['inputs'][name] = {case.name: case.metadata() for case in cases}
                orders = {}
                runtime = programs.runtimes(self.dest / name, cases, TOOLS, 5, orders=orders)
                commands = programs.build_commands(name, self.dest / name, TOOLS)
                report['workloads'][name] = {
                    'build_commands': {key: commands[key] for key in (*NATIVE, *WASM)},
                    'runtime': runtime, 'orders': orders, 'paired': programs.paired_timings(name, runtime),
                    'checks': {case.name: {key: {'status': case.status, 'stdout': case.stdout.decode('ascii')}
                                           for key in (*NATIVE, *WASM, 'unified-debug')} for case in cases},
                    'build': programs.build_times(name, self.dest / 'build-timing' / name, TOOLS, {}, 5),
                    'artifacts': {key: {'bytes': 1234} for key in (*NATIVE, *WASM, 'unified-debug')},
                }
        return report

    def test_both_ports_report_every_runner_and_metric(self):
        report = self.mock_report()
        (self.dest / 'report.json').write_text(json.dumps(report))
        with patch.object(programs, 'run') as run:
            ports.main()
        tools = {key: str(Path(key).resolve()) for key in ('blood', 'goose')}
        self.assertEqual(run.call_args_list, [call(phase, self.dest, 5, WORKLOADS, **tools)
                                              for phase in ('validate', 'measure')])
        markdown = (self.dest / 'summary.md').read_text()
        for name, count in [('hash-mix', 12), ('split-once', 6)]:
            entry = report['workloads'][name]
            self.assertEqual(len(entry['checks']), count)
            ports.summary.check_rounds(name, entry)
            for size in ROUNDS:
                self.assertCountEqual(entry['runtime'][size], (*NATIVE, *WASM))
                self.assertIn(f'| {name} | {size} |' + ' 2.50 |' * len(NATIVE), markdown)
                self.assertIn(f'| {name} | {size} | 1.50 | 1.50 |', markdown)
                for key in WASM:
                    self.assertIn(f'| {name} | {size} | {key} | 2.50 | 0.10 | 0.20 | 0.30 | 0.40 | 1.50 |', markdown)
            self.assertIn(f'| {name} | 0.50 | 0.50 | 0.50 |', markdown)
            self.assertIn(f'| {name} |' + ' 3.50 |' * 9, markdown)
            self.assertIn(f'| {name} |' + ' 1234 |' * 9, markdown)

    def test_incomplete_oracle_and_runtime_evidence_is_rejected(self):
        report = self.mock_report()
        split = report['workloads']['split-once']
        timing = split['runtime']['medium']['blood']['process_ms']
        with patch.dict(timing, samples_ms=timing['samples_ms'][:-1]):
            with self.assertRaisesRegex(ValueError, 'split-once/medium/blood/process_ms'):
                ports.summary.require_complete(report, expected_programs=WORKLOADS)
        for mapping, key in [(split['checks']['edges'], 'blood'), (report['inputs']['split-once'], 'empty'),
                             (split['runtime']['medium'], 'zig'),
                             (report['workloads']['hash-mix']['runtime']['large'], 'goose')]:
            with self.subTest(key=key), patch.dict(mapping):
                del mapping[key]
                with self.assertRaises(ValueError):
                    ports.summary.require_complete(report, expected_programs=WORKLOADS)
