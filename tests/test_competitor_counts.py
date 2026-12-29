"""Competitor measurements must use validated inputs and binaries."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import competitor_counts as counts


RELEASES = ('unified-release', 'c', 'rust', 'go', 'zig', 'blood', 'goose')
WORKLOADS = ('expressions', 'packets', 'nbody', 'binary-trees', 'word-count', 'json',
             'sort', 'group-by', 'log-summary', 'config-check', 'kv', 'hash-mix', 'split-once')
EVENTS = 'Ir I1mr ILmr Dr D1mr DLmr Dw D1mw DLmw Bc Bcm Bi Bim'.split()
RAW = dict(zip(EVENTS, (1000, 10, 5, 400, 20, 3, 200, 10, 1, 50, 7, 10, 0), strict=True))


def option_path(args, prefix):
    return Path(next(str(arg)[len(prefix):] for arg in args if str(arg).startswith(prefix)))


def profile(args, raw=RAW):
    path = option_path(args, '--cachegrind-out-file=')
    path.write_text('events: ' + ' '.join(raw) + '\nsummary: ' + ' '.join(map(str, raw.values())) + '\n')


@patch.object(counts.sys, 'platform', 'linux')
class ElfLinkage(unittest.TestCase):
    headers = 'Program Headers:\n  LOAD 0x0\n'
    dynamic = ('  INTERP 0x100\n      [Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]\n'
               'Dynamic section at offset 0x200 contains 3 entries:\n'
               ' 0x1 (NEEDED)  Shared library: [libm.so.6]\n'
               ' 0x1 (NEEDED)  Shared library: [libc.so.6]\n 0x0 (NULL) 0x0\n')

    def test_reads_interpreter_and_ordered_direct_dependencies(self):
        program = Path('/tmp/test release')
        result = subprocess.CompletedProcess([], 0, self.headers + self.dynamic, '')
        with patch.object(counts.subprocess, 'run', return_value=result) as inspect:
            data = counts.elf_linkage(program, 3)
        self.assertEqual(inspect.call_args.args[0], ['readelf', '-lW', '-dW', program])
        self.assertEqual(inspect.call_args.kwargs['env']['LC_ALL'], 'C')
        self.assertEqual(inspect.call_args.kwargs['timeout'], 3)
        self.assertEqual(data, {'interpreter': '/lib64/ld-linux-x86-64.so.2',
                                'needed': ['libm.so.6', 'libc.so.6']})

    def test_no_interpreter_or_dependencies_with_and_without_dynamic_section(self):
        for tail in ('There is no dynamic section in this file.',
                     'Dynamic section at offset 0x200 contains 1 entry:\n 0x0 (NULL) 0x0'):
            result = subprocess.CompletedProcess([], 0, self.headers + tail, '')
            with self.subTest(tail=tail), patch.object(counts.subprocess, 'run', return_value=result):
                self.assertEqual(counts.elf_linkage('program', 10), {'interpreter': None, 'needed': []})

    def test_missing_tool_and_incomplete_output_never_imply_no_dependencies(self):
        for reply in (FileNotFoundError('missing'), subprocess.TimeoutExpired('readelf', 1),
                      subprocess.CompletedProcess([], 1, '', 'not ELF'),
                      subprocess.CompletedProcess([], 0, self.headers, ''),
                      subprocess.CompletedProcess([], 0, self.headers + self.dynamic.replace('Shared library', '?'), ''),
                      subprocess.CompletedProcess([], 0, self.headers + self.dynamic.replace('Requesting', '?'), '')):
            with self.subTest(reply=reply), patch.object(counts.subprocess, 'run', side_effect=[reply]):
                self.assertIn('unavailable', counts.elf_linkage('program', 1))


class CompetitorCounts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(counts.bp.GENERATORS))
        self.linkage = self.enterContext(patch.object(counts, 'elf_linkage', return_value={'unavailable': 'fixture'}))
        self.manifest = {
            'complete': True, 'system': {'zig_available': True, 'tools': {
                key: key for key in ('clang', 'rustc', 'go', 'node', 'zig', 'blood', 'goose')}},
            'inputs': {}, 'workloads': {}}
        self.case = counts.bp.Case('small', b'input', b'expected', stderr=b'')
        self.add_workload('packets', [self.case])

    def add_workload(self, name, cases):
        counts.bp.GENERATORS[name] = lambda: cases
        self.manifest['inputs'][name] = {case.name: case.metadata() for case in cases}
        base = self.root / name
        keys = (*RELEASES, 'unified-debug', 'clang-wasm', 'direct-wasm')
        for key in keys:
            path = counts.bp.artifact(base, key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f'{name}/{key}'.encode())
        self.manifest['workloads'][name] = {'artifacts': counts.bp.artifact_inventory(base, keys)}

    def test_incomplete_validation_is_rejected(self):
        self.manifest['complete'] = False
        with self.assertRaisesRegex(ValueError, 'completion'):
            counts.measure(self.root, self.manifest, 'small', 1)

    def test_only_validated_ports_run_with_an_older_manifest(self):
        self.manifest['system'] = {'zig_available': False}
        with patch.object(counts, 'count', side_effect=FileNotFoundError('missing')) as launch:
            rows = counts.measure(self.root, self.manifest, 'small', 1)['packets']
        self.assertEqual(tuple(rows), counts.bp.NATIVE)
        self.assertEqual(launch.call_count, len(counts.bp.NATIVE))

    def test_require_seven_rejects_missing_compiler_even_if_artifact_exists(self):
        for key in ('zig', 'blood', 'goose'):
            with self.subTest(key=key), patch.dict(self.manifest['system']['tools'], {key: None}), \
                    patch.object(counts, 'count') as launch:
                with self.assertRaises(ValueError):
                    counts.measure(self.root, self.manifest, 'small', 1, require_seven=True)
                launch.assert_not_called()

    def test_all_thirteen_workloads_use_only_the_seven_release_programs(self):
        for name in WORKLOADS:
            self.add_workload(name, [counts.bp.Case('medium', name.encode(), b'expected', stderr=b'')])
        launches = []
        controls = {case.data: case for case in counts.split_controls().values()}
        self.assertEqual(len(controls), 4)
        self.assertEqual({len(data) for data in controls}, {69631})
        control_launches = []

        def run(args, *, cwd, stdin, env, timeout, **kwargs):
            program = Path(args[-1])
            name, key = program.parent.parent.name, program.parent.name
            self.assertEqual(program, counts.bp.artifact(self.root / name, key))
            data = stdin.read()
            if data in controls:
                self.assertEqual(name, 'split-once')
                self.assertEqual(timeout, 10)
                case = controls[data]
                control_launches.append((case.name, key))
                if key == 'goose' and case.name == 'last-byte':
                    raise FileNotFoundError('missing profiler')
                ir = {'first-byte': 100, 'last-byte': 500, 'miss-33': 200, 'miss-135': 300}[case.name]
                profile(args, {**RAW, 'Ir': ir})
                return subprocess.CompletedProcess(args, 0, stdout=case.stdout, stderr=b'')
            self.assertEqual(data, name.encode())
            self.assertEqual(env['GOMAXPROCS'], '1')
            self.assertEqual(timeout, 17)
            self.assertIn('--cache-sim=yes', args)
            self.assertIn('--branch-sim=yes', args)
            self.assertNotEqual(option_path(args, '--log-file=').parent, cwd)
            self.assertNotEqual(option_path(args, '--cachegrind-out-file=').parent, cwd)
            launches.append((name, key))
            profile(args)
            return subprocess.CompletedProcess(args, 0, stdout=b'expected', stderr=b'')

        with patch.object(counts.subprocess, 'run', side_effect=run):
            rows = counts.measure(self.root, self.manifest, 'medium', 1, require_seven=True, timeout=17)
        self.assertCountEqual(launches, [(name, key) for name in WORKLOADS for key in RELEASES])
        self.assertCountEqual(control_launches, [(case.name, key) for case in controls.values() for key in RELEASES])
        for case in controls.values():
            recorded = rows['split-once']['c']['split_controls'][case.name]
            self.assertEqual(recorded['input'], case.metadata())
            self.assertEqual(recorded['events'][0]['Ir'], recorded['median'])
        self.assertCountEqual([call.args[0] for call in self.linkage.call_args_list],
                              [counts.bp.artifact(self.root / name, key) for name in WORKLOADS for key in RELEASES])
        self.assertCountEqual(rows, WORKLOADS)
        for name, ports in rows.items():
            self.assertEqual(tuple(ports), RELEASES)
            for key, row in ports.items():
                self.assertEqual(row['instructions'], [1000])
                self.assertEqual(row['median'], 1000)
                self.assertEqual(row['sha256'], counts.bp.digest(f'{name}/{key}'.encode()))
                self.assertEqual(row['events'], [RAW])

        report = dict(system={}, workloads=rows, size='medium', samples=1, resource_samples=0)
        table = counts.summary(report)
        self.assertIn('| unified-release | +400 | +300 | -100 |', table)
        self.assertIn('| goose | — | — | -100 |', table)
        self.assertIn('split-once/goose/last-byte Cachegrind — missing profiler', table)
        self.assertIn('| I1 misses | Data reads | Data writes | Conditional branches | Indirect branches |', table)
        self.assertCountEqual([event for keys in counts.CACHE_COLUMNS.values() for event in keys], EVENTS)
        for name in WORKLOADS:
            for release in RELEASES:
                self.assertIn(f'| {name} | {release} | 1,000 | 30 | 9 | 7 | 10 | 400 | 200 | 50 | 10 |', table)

    def test_split_controls_still_check_exact_output(self):
        self.add_workload('split-once', [self.case])

        def run(args, **kwargs):
            profile(args)
            return subprocess.CompletedProcess(args, 0, stdout=self.case.stdout, stderr=b'')

        with patch.object(counts.subprocess, 'run', side_effect=run):
            with self.assertRaisesRegex(ValueError, 'first-byte'):
                counts.measure(self.root, self.manifest, 'small', 1)

    def test_samples_preserve_outliers(self):
        samples = iter([2, 90, 1] * len(RELEASES))

        def run(args, **kwargs):
            profile(args, {**RAW, 'Ir': next(samples)})
            return subprocess.CompletedProcess(args, 0, stdout=self.case.stdout, stderr=b'')

        with patch.object(counts.subprocess, 'run', side_effect=run):
            rows = counts.measure(self.root, self.manifest, 'small', 3)['packets']
        for row in rows.values():
            self.assertEqual(row['instructions'], [2, 90, 1])
            self.assertEqual([events['Ir'] for events in row['events']], row['instructions'])
            self.assertEqual(row['median'], 2)

    def test_changed_binary_or_input_prevents_measurement(self):
        with patch.object(counts, 'count') as measure:
            metadata = self.manifest['inputs']['packets']['small']
            for field, changed in [('bytes', 12), ('sha256', 'other'), ('expected_status', 1),
                                   ('expected_stdout', 'other'), ('expected_stderr', 'other')]:
                with self.subTest(field=field), patch.dict(metadata, {field: changed}):
                    with self.assertRaisesRegex(ValueError, 'validated'):
                        counts.measure(self.root, self.manifest, 'small', 1)
            for key in ('zig', 'blood', 'goose'):
                path = counts.bp.artifact(self.root / 'packets', key)
                original = path.read_bytes()
                path.write_bytes(b'X' * len(original))
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'artifact changed'):
                    counts.measure(self.root, self.manifest, 'small', 1)
                path.write_bytes(original)
            measure.assert_not_called()

    def test_each_sample_checks_status_stdout_and_declared_stderr(self):
        for status, out, err in [(1, self.case.stdout, b'unrecognised instruction'), (0, b'wrong', b''),
                                 (0, self.case.stdout, b'wrong')]:
            def run(args, **kwargs):
                profile(args)
                return subprocess.CompletedProcess(args, status, stdout=out, stderr=err)
            with self.subTest(status=status, out=out, err=err), patch.object(counts.subprocess, 'run', side_effect=run):
                with self.assertRaises(ValueError):
                    counts.measure(self.root, self.manifest, 'small', 1)

    def test_missing_events_and_zero_instructions_are_invalid(self):
        incomplete = [{k: v for k, v in RAW.items() if k != missing} for missing in EVENTS]
        for raw in [*incomplete, {**RAW, 'Ir': 0}, {**RAW, 'D1mw': -1}]:
            def run(args, **kwargs):
                profile(args, raw)
                return subprocess.CompletedProcess(args, 0, stdout=self.case.stdout, stderr=b'')
            with self.subTest(raw=raw), patch.object(counts.subprocess, 'run', side_effect=run):
                with self.assertRaises(ValueError):
                    counts.measure(self.root, self.manifest, 'small', 1)

    def test_success_without_a_new_profile_cannot_reuse_the_previous_sample(self):
        def run(args, **kwargs):
            if launch.call_count == 1:
                profile(args)
            return subprocess.CompletedProcess(args, 0, stdout=self.case.stdout, stderr=b'')

        with patch.object(counts.subprocess, 'run', side_effect=run) as launch:
            with self.assertRaisesRegex(ValueError, 'missing Cachegrind profile'):
                counts.measure(self.root, self.manifest, 'small', 2)
            self.assertEqual(launch.call_count, 2)

    def test_kv_samples_restore_and_verify_store_for_every_port(self):
        case = counts.bp.Case('small', b'set a 2\nget a\n', b'2\n', args=('s.kv', 'batch'),
                              files=(('s.kv', b'initial'),), final_files=(('s.kv', b'updated'),))
        self.manifest['workloads'].clear()
        self.manifest['inputs'].clear()
        self.add_workload('kv', [case])

        def run(args, *, cwd, stdin, **kwargs):
            self.assertEqual(tuple(args[-2:]), case.args)
            self.assertEqual(stdin.read(), case.data)
            self.assertEqual({p.name: p.read_bytes() for p in cwd.iterdir()}, dict(case.files))
            if args[0] == 'strace':
                path = args[args.index('-o') + 1]
                self.assertNotEqual(path.parent, cwd)
                path.write_text('   calls syscall\n--------- --------\n   11 pread64\n   1 fsync\n--------- --------\n 12 total\n')
            else:
                profile(args)
            if update:
                for name, content in case.final_files:
                    (cwd / name).write_bytes(content)
            return subprocess.CompletedProcess(args, 0, stdout=case.stdout, stderr=b'')

        with patch.object(counts.subprocess, 'run', side_effect=run) as execute:
            update = True
            rows = counts.measure(self.root, self.manifest, 'small', 2, trace_kv=True)['kv']
            self.assertEqual(tuple(rows), RELEASES)
            self.assertEqual(execute.call_count, 3 * len(RELEASES))
            for row in rows.values():
                self.assertEqual(row['io_calls']['pread64'], 11)
                self.assertEqual(row['io_calls']['fsync'], 1)
                self.assertEqual(row['io_calls']['rename'], 0)
            report = dict(system={}, workloads={'kv': rows}, size='small', samples=2, resource_samples=0)
            self.assertIn('| blood | 0 | 11 |', counts.summary(report))
            update = False
            with self.assertRaisesRegex(ValueError, 'expected final files'):
                counts.measure(self.root, self.manifest, 'small', 1, trace_kv=True)

    def test_missing_traces_keep_seven_rows_and_never_look_like_zero_calls(self):
        rows = {key: dict(median=RAW['Ir'], events=[RAW], io_calls=dict.fromkeys(counts.KV_CALLS, 0))
                for key in RELEASES}
        for row in rows.values():
            row['io_calls']['read'] = 1
        rows['blood']['io_calls'] = {'unavailable': 'no strace'}
        del rows['goose']['io_calls']
        rows['zig']['unavailable'] = 'unsupported instruction'
        report = dict(system={}, workloads={'kv': rows}, size='medium', samples=1, resource_samples=0)
        text = counts.summary(report)
        table = text.split('### KV batch')[1].split('### Unavailable')[0]
        lines = [line for line in table.splitlines() if line.startswith('| ')][1:]
        self.assertEqual([line.split('|')[1].strip() for line in lines], list(RELEASES))
        self.assertTrue(all(line.count('|') == len(counts.KV_CALLS) + 2 for line in lines))
        self.assertIn('| zig | 1 | 0 |', table)
        for key in ('blood', 'goose'):
            self.assertIn(f'| {key} | unavailable |' + ' — |' * (len(counts.KV_CALLS) - 1), table)
        self.assertIn('kv/blood syscall counts — no strace', text)
        self.assertIn('kv/goose syscall counts — missing syscall sample', text)
        self.assertIn('6/7 program and release combinations measured', text)
        self.assertIn('excludes kernel work', text)
        self.assertIn('cannot identify the synced file', table)
        self.assertNotIn('### Native resources', text)

    def test_resource_table_keeps_missing_sizes_separate_from_cachegrind(self):
        row = dict(median=RAW['Ir'], events=[RAW], resources={'medium': {'unavailable': 'no wait4'}})
        report = dict(system={}, workloads={'kv': {'blood': row}}, size='medium', samples=1, resource_samples=3)
        text = counts.summary(report)
        self.assertIn('| kv | blood | 1,000 |', text)
        for size in counts.bp.SIZES:
            self.assertIn(f'| kv | blood | {size} | unavailable |', text)
        self.assertIn('kv/blood/medium resources — no wait4', text)
        self.assertIn('kv/blood/large resources — missing resource sample', text)
        self.assertNotIn('### KV batch', text)

    def test_invalid_syscall_counts_do_not_pass_as_zero(self):
        for text in ('', '1 fsync', '2 fsync\n1 total', '1 fsync\n1 fsync\n1 total', 'bad write', '0 total'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                counts.parse_calls(text)

    def test_unavailable_counts_cannot_be_confused_with_zero_or_partial_samples(self):
        launches = []

        def run(args, **kwargs):
            key = Path(args[-1]).parent.name
            launches.append(key)
            if key == 'blood':
                option_path(args, '--log-file=').write_text('vex: unrecognised instruction at 0x1234\n')
                return subprocess.CompletedProcess(args, -4, stdout=b'', stderr=b'')
            if key == 'goose':
                raise FileNotFoundError('no Valgrind installation')
            if key == 'go' and launches.count('go') == 2:
                raise subprocess.TimeoutExpired(args, 17)
            profile(args)
            return subprocess.CompletedProcess(args, 0, stdout=self.case.stdout, stderr=b'')

        with patch.object(counts.subprocess, 'run', side_effect=run):
            rows = counts.measure(self.root, self.manifest, 'small', 3, timeout=17)['packets']
        self.assertEqual(launches.count('go'), 2)
        for key, reason in [('blood', 'instruction'), ('goose', 'Valgrind'), ('go', '17')]:
            row = rows[key]
            self.assertIn(reason, row['unavailable'])
            self.assertEqual(row['instructions'], [])
            self.assertEqual(row['events'], [])
            self.assertIsNone(row['median'])
            self.assertNotIn('event_medians', row)
        self.assertEqual(rows['zig']['event_medians'], RAW)
        self.assertNotIn('unavailable', rows['zig'])

    def test_resource_sampling_validates_every_size_and_keeps_count_failures_separate(self):
        sizes = ('small', 'medium', 'large')
        cases = [counts.bp.Case(size, size.encode(), b'expected', stderr=b'') for size in sizes]
        self.add_workload('packets', cases)
        launches = []

        def resources(program, case, work, timeout):
            key = program.parent.name
            launches.append((key, case.name))
            self.assertEqual((work / 'input').read_bytes(), case.data)
            self.assertEqual(timeout, 29)
            if key == 'zig' and case.name == 'large':
                raise counts.Unavailable('no resource supervision')
            sample = launches.count((key, case.name))
            return {'peak_rss_kib': 100 * sample, 'user_cpu_us': 12, 'input_blocks': 0}

        def run(args, *, stdin, **kwargs):
            self.assertEqual(stdin.read(), b'medium')
            if Path(args[-1]).parent.name == 'blood':
                raise FileNotFoundError('no profiler')
            profile(args)
            return subprocess.CompletedProcess(args, 0, stdout=b'expected', stderr=b'')

        with patch.object(counts, 'resource_sample', resources), patch.object(counts.subprocess, 'run', side_effect=run) as execute:
            with patch.dict(self.manifest['inputs']['packets']['large'], {'expected_stdout': 'changed'}):
                with self.assertRaisesRegex(ValueError, 'validated'):
                    counts.measure(self.root, self.manifest, 'medium', 1, resources=True)
                self.assertFalse(launches)
                execute.assert_not_called()
            rows = counts.measure(self.root, self.manifest, 'medium', 1, resources=True,
                                  resource_samples=2, timeout=29)['packets']
            self.assertEqual(execute.call_count, len(RELEASES))
        for key, row in rows.items():
            self.assertCountEqual(row['resources'], sizes)
            for size, data in row['resources'].items():
                if key == 'zig' and size == 'large':
                    self.assertIn('supervision', data['unavailable'])
                    self.assertNotIn('medians', data)
                    self.assertEqual(row['median'], 1000)
                    continue
                self.assertEqual([x['peak_rss_kib'] for x in data['samples']], [100, 200])
                self.assertEqual(data['medians'], {'peak_rss_kib': 150, 'input_blocks': 0, 'user_cpu_us': 12})
        self.assertIsNone(rows['blood']['median'])

    def test_cli_reports_validation_identity_and_medians_of_per_run_misses(self):
        evidence = {'unified-release': {'interpreter': '/lib/ld.so', 'needed': ['libc.so', 'libm.so']},
                    'zig': {'interpreter': None, 'needed': []}}
        self.linkage.side_effect = lambda path, timeout: evidence.get(path.parent.name, {'unavailable': 'no readelf'})
        self.manifest['system'].update(git_head='test-revision', platform='test-os', cpu='test-cpu')
        validation = json.dumps(self.manifest).encode()
        (self.root / 'validation.json').write_bytes(validation)
        destination = self.root / 'reports'
        misses = iter([(1, 100), (100, 1), (1, 1)] * (len(RELEASES) - 1))

        def run(args, **kwargs):
            if Path(args[-1]).parent.name == 'goose':
                raise FileNotFoundError('missing profiler')
            reads, writes = next(misses)
            profile(args, {**RAW, 'D1mr': reads, 'D1mw': writes})
            return subprocess.CompletedProcess(args, 0, stdout=self.case.stdout, stderr=b'')

        with (patch('sys.argv', ['counts', str(self.root), '--size', 'small', '--samples', '3',
                                 '--require-seven', '--output-dir', str(destination)]),
              patch.object(counts.subprocess, 'check_output', return_value='valgrind-test\n'),
              patch.object(counts.subprocess, 'run', side_effect=run)):
            counts.main()
        report = json.loads((destination / 'metrics.json').read_text())
        self.assertEqual(report['validation_sha256'], counts.bp.digest(validation))
        self.assertEqual(report['system'], self.manifest['system'])
        self.assertEqual(report['valgrind'], 'valgrind-test')
        self.assertIsNone(report['workloads']['packets']['goose']['median'])
        summary = (destination / 'summary.md').read_text(encoding='utf-8')
        self.assertIn('| packets | blood | 1,000 | 101 | 9 | 7 |', summary)
        self.assertIn('| packets | goose | unavailable |' + ' — |' * 8, summary)
        self.assertIn('missing profiler', summary)
        self.assertEqual(report['workloads']['packets']['unified-release']['elf_linkage'], evidence['unified-release'])
        self.assertIn('| packets | unified-release | /lib/ld.so | libc.so, libm.so |', summary)
        self.assertIn('| packets | zig | None | None |', summary)
        self.assertIn('packets/blood ELF linkage — no readelf', summary)
