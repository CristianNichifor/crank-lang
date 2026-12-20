"""Small evidence-contract tests for persistent compile comparisons."""
import copy
import ctypes
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.bench import benchmark_semantic_session as bench

class SemanticSessionBenchmarkTests(unittest.TestCase):
    def test_graph_fingerprint_includes_metadata_omitted_from_ir_dump(self):
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as directory:
            entry = Path(directory) / 'main.crk'
            entry.write_text('fn main()->i32 { let n = 7 return n }')
            ir = checked(entry)
        fingerprint = bench.canonical_ir_sha256(ir)
        self.assertEqual(bench.canonical_ir_sha256(copy.deepcopy(ir)), fingerprint)
        for field in ('binding_info', 'source_inputs', 'analysis_stats'):
            changed = copy.deepcopy(ir)
            getattr(changed, field)['benchmark_probe'] = 'changed'
            self.assertNotEqual(bench.canonical_ir_sha256(changed), fingerprint, field)
        changed = copy.deepcopy(ir)
        changed.functions['main'].token.line += 1
        self.assertNotEqual(bench.canonical_ir_sha256(changed), fingerprint)

    def test_graph_fingerprint_refuses_unsupported_state(self):
        from crank_lang.ir.ir import ProgramIR
        ir = ProgramIR()
        ir.future_unknown_state = object()
        with self.assertRaises((TypeError, ValueError)):
            bench.canonical_ir_sha256(ir)

    def test_graph_fingerprint_preserves_aliases_and_refuses_cycles(self):
        from crank_lang.frontend.frontend import Node, Token
        from crank_lang.ir.ir import ProgramIR
        node = Node('literal', Token('number', '7', 0, 1, 1, 1), 7)
        shared = ProgramIR(functions={'a': node, 'b': node})
        fingerprint = bench.canonical_ir_sha256(shared)
        reordered = copy.deepcopy(shared)
        reordered.functions = dict(reversed(list(reordered.functions.items())))
        self.assertNotEqual(bench.canonical_ir_sha256(reordered), fingerprint)
        unshared = copy.deepcopy(shared)
        unshared.functions['b'] = copy.deepcopy(unshared.functions['b'])
        self.assertNotEqual(bench.canonical_ir_sha256(unshared), fingerprint)
        shared.future_cycle = shared
        with self.assertRaises((ValueError, TypeError)):
            bench.canonical_ir_sha256(shared)

    def test_record_field_evaluation_order_changes_graph_fingerprint(self):
        from tools.checks.conformance import checked
        from crank_lang.frontend.frontend import expression_children
        from crank_lang.interpreter.runtime import Interpreter
        with tempfile.TemporaryDirectory() as directory:
            entry = Path(directory) / 'main.crk'
            entry.write_text(
                'type Pair { first: i32, second: i32 }\n'
                'fn tick(n: i32)->i32 { print(n) return n }\n'
                'fn main()->i32 { let pair = Pair { first: tick(1), second: tick(2) } '
                'return pair.first + pair.second }')
            original = checked(entry)
        changed = copy.deepcopy(original)
        pending = [changed.functions['main']]
        while pending:
            node = pending.pop()
            if node.kind == 'record':
                fields = node.attrs['fields']
                self.assertEqual(list(fields), ['first', 'second'])
                self.assertTrue(all(value.kind == 'call' for value in fields.values()))
                # Preserve expression nodes/tokens and values; reverse only order.
                node.attrs['fields'] = dict(reversed(list(fields.items())))
                break
            pending.extend(expression_children(node))
        else:
            self.fail('Expected a real lowered record constructor')
        before = bench.canonical_ir_sha256(original)
        self.assertEqual(bench.canonical_ir_sha256(copy.deepcopy(original)), before)
        self.assertNotEqual(bench.canonical_ir_sha256(changed), before)
        for ir, trace in ((original, '1\n2\n'), (changed, '2\n1\n')):
            output = StringIO()
            with redirect_stdout(output):
                value = Interpreter(ir).invoke(ir.functions['main'], {})
            self.assertEqual(value, 3)
            self.assertEqual(output.getvalue(), trace)

    def test_worker_peak_rss_normalizes_known_platform_units(self):
        getrusage = Mock()
        resource = SimpleNamespace(RUSAGE_SELF=0, getrusage=getrusage)
        with patch.dict(sys.modules, {'resource': resource}):
            for platform, raw, expected in [('linux', 4096, 4096), ('darwin', 4096, 4),
                                            ('darwin', 4097, 5), ('darwin', 0, 0)]:
                with self.subTest(platform=platform, raw=raw), patch.object(bench.sys, 'platform', platform):
                    getrusage.return_value.ru_maxrss = raw
                    self.assertEqual(bench._worker_peak_rss(bench.RSS_SCOPE),
                                     {'value': expected, 'unit': 'KiB', 'scope': bench.RSS_SCOPE})
                    getrusage.assert_called_with(resource.RUSAGE_SELF)
            with patch.object(bench.sys, 'platform', 'unknown'), self.assertRaisesRegex(ValueError, 'unit'):
                bench._worker_peak_rss(bench.RSS_SCOPE)
            getrusage.return_value.ru_maxrss = -1
            with patch.object(bench.sys, 'platform', 'darwin'), self.assertRaisesRegex(ValueError, 'Invalid'):
                bench._worker_peak_rss(bench.RSS_SCOPE)

    def test_windows_worker_reads_peak_working_set_without_resource(self):
        kernel32 = Mock()
        process = ctypes.c_void_p(-1).value
        kernel32.GetCurrentProcess.return_value = process
        size_t = ctypes.sizeof(ctypes.c_size_t)
        peak_bytes = ((1 << 32) if size_t == 8 else 4096) + 1

        def get_memory_info(handle, counters_pointer, size):
            counters_type = kernel32.K32GetProcessMemoryInfo.argtypes[1]._type_
            self.assertEqual(handle, process)
            self.assertEqual(size, 8 + 8 * size_t)
            counters = ctypes.cast(counters_pointer, ctypes.POINTER(counters_type)).contents
            self.assertEqual(counters.cb, size)
            self.assertEqual(counters_type.peak_working_set_size.offset, 8)
            counters.working_set_size = 4096
            counters.peak_working_set_size = peak_bytes
            return 1

        kernel32.K32GetProcessMemoryInfo.side_effect = get_memory_info
        with (patch.dict(sys.modules, {'resource': None}),
              patch.object(bench.sys, 'platform', 'win32'),
              patch.object(ctypes, 'WinDLL', return_value=kernel32, create=True) as load):
            result = bench._worker_peak_rss(bench.RSS_SCOPE)
        load.assert_called_once_with('kernel32', use_last_error=True)
        kernel32.GetCurrentProcess.assert_called_once_with()
        kernel32.K32GetProcessMemoryInfo.assert_called_once()
        self.assertIs(kernel32.GetCurrentProcess.restype, ctypes.c_void_p)
        self.assertEqual(result, {'value': (peak_bytes + 1023) // 1024, 'unit': 'KiB', 'scope': bench.RSS_SCOPE})

    def test_windows_worker_surfaces_memory_counter_failure(self):
        kernel32 = Mock()
        kernel32.K32GetProcessMemoryInfo.return_value = 0
        with (patch.dict(sys.modules, {'resource': None}),
              patch.object(bench.sys, 'platform', 'win32'),
              patch.object(ctypes, 'WinDLL', return_value=kernel32, create=True),
              patch.object(ctypes, 'get_last_error', return_value=5, create=True),
              patch.object(ctypes, 'WinError', return_value=OSError('counter unavailable'), create=True) as error):
            with self.assertRaisesRegex(OSError, 'counter unavailable'):
                bench._worker_peak_rss(bench.RSS_SCOPE)
        error.assert_called_once_with(5)

    def test_statistics_refuse_empty_evidence(self):
        self.assertEqual(bench.stats([4, 1, 3, 2]), {'median': 2.5, 'min': 1, 'max': 4})
        with self.assertRaises((ValueError, TypeError)):
            bench.stats([])


class SemanticSessionWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.root = Path(cls.directory.name)
        cls.config = {'mode': 'verify', 'arm': 'fresh',
                      'workload': {'name': 'small', 'requested_lines': 40, 'modules': 2},
                      'work_dir': str(cls.root / 'work'), 'reference': None}
        cls.fresh = bench._launch(cls.root, cls.config, 'fresh')
        cls.session = bench._launch(cls.root, {**cls.config, 'arm': 'session', 'reference': cls.fresh}, 'session')

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_real_small_workers_match_complete_ir_and_discriminate_cache_hits(self):
        self.assertEqual(bench.ARMS, ('session', 'fresh'))
        self.assertEqual(bench.SCENARIOS, ('cold', 'unchanged', 'leaf-body', 'public-interface'))
        for record in (self.fresh, self.session):
            bench.validate_worker(record, reference=self.fresh)
            self.assertEqual(record['phase'], 'verified')
            self.assertEqual(tuple(sample['scenario'] for sample in record['samples']), bench.SCENARIOS)
            self.assertTrue(all(sample['duration_ns'] is None for sample in record['samples']))
        samples = self.session['samples']
        self.assertEqual([sample['cache_after'] for sample in samples], [
            {'hits': 0, 'misses': 1, 'size': 1},
            {'hits': 1, 'misses': 1, 'size': 1},
            {'hits': 1, 'misses': 2, 'size': 1},
            {'hits': 1, 'misses': 3, 'size': 1}])
        self.assertEqual(samples[0]['sources'], samples[1]['sources'])
        self.assertNotEqual(samples[1]['sources'], samples[2]['sources'])
        self.assertNotEqual(samples[2]['sources'], samples[3]['sources'])
        self.assertEqual(samples[0]['ir_sha256'], samples[1]['ir_sha256'])
        self.assertNotEqual(samples[1]['ir_sha256'], samples[2]['ir_sha256'])
        self.assertNotEqual(samples[2]['ir_sha256'], samples[3]['ir_sha256'])
        self.assertTrue(all(sample['cache_after'] is None for sample in self.fresh['samples']))

    def test_wrong_semantics_sources_scenario_order_and_cache_evidence_are_rejected(self):
        changes = [
            lambda record: record['samples'][1].update(ir_sha256='0' * 64),
            lambda record: record['samples'][2].update(sources={'changed.crk': '0' * 64}),
            lambda record: record['samples'].reverse(),
            lambda record: record['samples'][2]['cache_after'].update(hits=2, misses=1),
            lambda record: record['samples'][1].update(duration_ns=1),
            lambda record: record['compiler'].update(benchmark_drift=True),
        ]
        for change in changes:
            with self.subTest(change=change):
                record = copy.deepcopy(self.session)
                change(record)
                with self.assertRaises(ValueError):
                    bench.validate_worker(record, reference=self.fresh)

    def test_rss_is_nonnegative_process_highwater_with_explicit_units(self):
        for record in (self.fresh, self.session):
            rss = record['peak_rss']
            self.assertIs(type(rss['value']), int)
            self.assertGreaterEqual(rss['value'], 0)
            self.assertEqual(rss['unit'], 'KiB')
            self.assertIn('process', rss['scope'].lower())
        for field, value in (('value', -1), ('unit', 'bytes')):
            record = copy.deepcopy(self.session)
            record['peak_rss'][field] = value
            with self.assertRaises(ValueError):
                bench.validate_worker(record, reference=self.fresh)

    def measurement_report(self):
        def worker(arm, durations):
            record = copy.deepcopy(self.session if arm == 'session' else self.fresh)
            record['phase'] = 'measured'
            for sample, elapsed in zip(record['samples'], durations):
                sample['duration_ns'] = elapsed
            return record
        return {'phase': 'measure', 'verification': {'workloads': {'small': self.fresh}},
                'rounds': [
                    {'round': i, 'workloads': {'small': {
                        'session': worker('session', session),
                        'fresh': worker('fresh', fresh)}}}
                    for i, (session, fresh) in enumerate([
                        ([100, 20, 110, 120], [80, 80, 100, 100]),
                        ([200, 80, 220, 240], [160, 400, 200, 200]),
                        ([300, 240, 330, 360], [240, 40, 300, 300])])]}

    def test_summary_retains_samples_and_uses_paired_ratios(self):
        report = self.measurement_report()
        original = copy.deepcopy(report)
        summary = bench.summarize(report)
        unchanged = next(row for row in summary['compile']
                         if row['scenario'] == 'unchanged' and row['arm'] == 'session')
        self.assertEqual(unchanged['ns'], {'median': 80, 'min': 20, 'max': 240})
        paired = next(row for row in summary['paired'] if row['scenario'] == 'unchanged')
        # Median of the per-round ratios, not the ratio of independent medians.
        self.assertEqual(paired['session_over_fresh'], {'median': .25, 'min': .2, 'max': 6.0})
        rebuild = next(row for row in summary['session_rebuild'] if row['scenario'] == 'leaf-body')
        self.assertEqual(rebuild['rebuild_over_cold'], {'median': 1.1, 'min': 1.1, 'max': 1.1})
        self.assertEqual(paired['pairs'], 3)
        self.assertEqual(report, original)
        rendered = bench.render(report)
        self.assertIn('not end-to-end CLI', rendered)
        self.assertIn(bench.RSS_SCOPE, rendered)

    def test_summary_refuses_zero_durations_missing_arms_and_incomplete_rounds(self):
        changes = [
            lambda report: report['rounds'].pop(),
            lambda report: report['rounds'][1]['workloads']['small'].pop('fresh'),
            lambda report: report['rounds'][1]['workloads']['small']['fresh']['samples'][0].update(duration_ns=0),
            lambda report: report['rounds'][1].update(round=0),
        ]
        for change in changes:
            with self.subTest(change=change):
                report = self.measurement_report()
                change(report)
                with self.assertRaises(ValueError):
                    bench.summarize(report)

    def test_worker_refuses_source_reference_drift(self):
        reference = copy.deepcopy(self.fresh)
        reference['samples'][0]['sources']['bench_changed.crk'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'source/reference drift'):
            bench._launch(self.root, {**self.config, 'mode': 'measure', 'arm': 'session',
                                      'reference': reference}, 'source-drift')
        failure = json.loads((self.root / 'source-drift.json').read_text())
        self.assertEqual(failure['phase'], 'failed')
        self.assertIn('before compilation', failure['error']['message'])

    def test_measurement_guards_reject_drift_and_small_round_count_before_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory)
            (dest / 'verification.json').write_text(json.dumps({
                'phase': 'verify', 'pins': {'compiler': 'before'}, 'workloads': {'small': self.fresh},
                'session_checks': {'small': self.session}}))
            with patch.object(bench, '_launch') as launch, patch.object(
                    bench, 'pins', return_value={'compiler': 'after'}), patch.object(
                    bench.time, 'perf_counter_ns', side_effect=AssertionError('clock read')):
                with self.assertRaisesRegex(ValueError, 'drift'):
                    bench.measure(dest)
                with self.assertRaisesRegex(ValueError, 'three'):
                    bench.measure(dest, rounds=2)
                launch.assert_not_called()
            self.assertFalse((dest / 'raw.json').exists())

    def test_measurement_requires_complete_verified_session_checks(self):
        changes = [
            lambda manifest: manifest.pop('session_checks'),
            lambda manifest: manifest['session_checks'].clear(),
            lambda manifest: manifest['session_checks']['small']['samples'][1]['cache_after'].update(hits=0),
        ]
        for change in changes:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                dest = Path(directory)
                manifest = {'phase': 'verify', 'pins': {'compiler': 'same'},
                            'workloads': {'small': copy.deepcopy(self.fresh)},
                            'session_checks': {'small': copy.deepcopy(self.session)}}
                change(manifest)
                (dest / 'verification.json').write_text(json.dumps(manifest))
                with patch.object(bench, 'pins', return_value=manifest['pins']), patch.object(
                        bench, '_launch') as launch:
                    with self.assertRaises(ValueError):
                        bench.measure(dest)
                    launch.assert_not_called()
                self.assertFalse((dest / 'raw.json').exists())

    def test_git_status_failure_cannot_authorize_measurement(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory)
            manifest = {'phase': 'verify', 'pins': {'compiler': 'same'},
                        'workloads': {'small': self.fresh}, 'session_checks': {'small': self.session}}
            (dest / 'verification.json').write_text(json.dumps(manifest))
            with patch.object(bench, 'pins', return_value=manifest['pins']), patch.object(
                    bench.scaling, 'command', return_value={
                        'status': 1, 'stdout': '', 'stderr': 'git status failed'}), patch.object(
                    bench, '_launch') as launch:
                with self.assertRaisesRegex(ValueError, 'command failed'):
                    bench.measure(dest)
                launch.assert_not_called()
            self.assertFalse((dest / 'raw.json').exists())

    def test_existing_measurement_evidence_is_preserved(self):
        for filename in ('raw.json', 'report.md'):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as directory:
                dest = Path(directory)
                manifest = {'phase': 'verify', 'pins': {'compiler': 'same'},
                            'workloads': {'small': self.fresh}, 'session_checks': {'small': self.session}}
                (dest / 'verification.json').write_text(json.dumps(manifest))
                target = dest / filename
                target.write_bytes(b'original evidence')
                with patch.object(bench, 'pins', return_value=manifest['pins']), patch.object(
                        bench.scaling, 'command', return_value={
                            'status': 0, 'stdout': '', 'stderr': ''}), patch.object(bench, '_launch') as launch:
                    with self.assertRaisesRegex(ValueError, 'already exists'):
                        bench.measure(dest)
                    launch.assert_not_called()
                self.assertEqual(target.read_bytes(), b'original evidence')
