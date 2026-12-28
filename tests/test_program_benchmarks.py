"""Small independent checks on the benchmark generator and result gate."""
import ast
import base64
import json
import operator
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import ci_competitor_summary as competitor_summary
from tools.bench import benchmark_programs
from tools.bench.benchmark_programs import (Case, binary_trees_output, check_outcome, expressions, nbody_energies,
                                packet_case, packets, summarize, word_count_case)


def expression_value(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -expression_value(node.operand)
    ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}
    return ops[type(node.op)](expression_value(node.left), expression_value(node.right))


class ProgramBenchmarkTests(unittest.TestCase):
    def test_expression_oracle_and_runtime_sizes(self):
        small, medium, large = expressions()[:3]
        values = [expression_value(ast.parse(line, mode='eval').body) for line in small.data.splitlines()]
        self.assertEqual(small.stdout, f'{len(values)} {sum(values)}\n'.encode())
        self.assertLess(len(small.data), len(medium.data))
        self.assertLess(len(medium.data), len(large.data))
        self.assertLessEqual(len(large.data), 2**20)

    def test_wire_digest_includes_header_and_trailer(self):
        case = packet_case('known', [(1, b'\xff')])
        self.assertEqual(case.data, bytes([1, 1, 0, 255, 1]))
        self.assertEqual(case.stdout, b'frames 1 bytes 1 tags 1 0 0 digest 54404\n')
        self.assertEqual(packet_case('empty', []).stdout, b'frames 0 bytes 0 tags 0 0 0 digest 1\n')

    def test_packet_generation_repeats_and_keeps_failures_distinct(self):
        cases = packets()
        self.assertEqual([c.metadata() for c in cases], [c.metadata() for c in packets()])
        self.assertEqual(len({c.name for c in cases}), len(cases))
        self.assertEqual({c.stdout for c in cases if c.status},
                         {b'truncated frame\n', b'checksum mismatch\n', b'invalid tag\n'})

    def test_split_once_workload_uses_the_first_separator(self):
        cases = {case.name: case for case in benchmark_programs.GENERATORS['split-once']()}
        self.assertEqual(cases['edges'].stdout, b'5 2 6 9 524 1055\n')
        self.assertEqual(cases['empty'].stdout, b'0 1 0 0 0 0\n')
        self.assertEqual(cases['trailing-newline'].stdout, b'1 1 3 5 329 541\n')
        self.assertLess(len(cases['small'].data), len(cases['medium'].data))
        self.assertLess(len(cases['medium'].data), len(cases['large'].data))
        repeated = benchmark_programs.GENERATORS['split-once']()
        self.assertEqual([c.metadata() for c in cases.values()], [c.metadata() for c in repeated])
        source = benchmark_programs.source_path('split-once')
        self.assertTrue(source.is_file())
        self.assertTrue(source.with_name('main.c').is_file())

    def test_queue_and_group_count_cases(self):
        from tools.bench.bench_changed import PROGRAM_WORKLOADS
        for name in ('reading-queue', 'task-read-group'):
            self.assertIn(name, PROGRAM_WORKLOADS)
            self.assertTrue(benchmark_programs.source_path(name).is_file())
            self.assertEqual([c.name for c in benchmark_programs.GENERATORS[name]()], list(benchmark_programs.SIZES))
        queue = benchmark_programs.reading_queue()[0]
        self.assertEqual(queue.data.splitlines(), [b'42', b'0.5', b'65536', b'42', b'7'] * 4)
        self.assertEqual(queue.stdout, b'20 42 19 28\n')
        group = benchmark_programs.task_read_group()[1]
        self.assertEqual(dict(group.files)['right'], b'BC')
        self.assertEqual(group.stdout, b'65 67 67 68\n66 66 68 69\n')

    def test_standard_oracles_match_published_values(self):
        # Benchmarks Game reference: -0.169075164 and, after 1000 steps, -0.169087605.
        self.assertEqual(nbody_energies(1000), (-169075163, -169087605))
        self.assertEqual(binary_trees_output(4), b'stretch tree of depth 5 check 63\n'
                         b'16 trees of depth 4 check 496\nlong lived tree of depth 4 check 31\n')
        self.assertEqual(word_count_case('t', b'a bb a\nccc bb a').stdout,
                         b'words 6 distinct 3 max 3 squares 14\n')

    def test_kv_local_go_version(self):
        bench = benchmark_programs
        self.assertFalse(bench.kv_go_supported(None))
        for version, supported in [('1.24.99', False), ('1.25.0', True), ('1.27.4', True),
                                   ('2.0', True), ('unknown', False)]:
            reply = mock.Mock(returncode=0, stdout=f'go version go{version} linux/amd64'.encode())
            with self.subTest(version=version), mock.patch.object(bench, 'command', return_value=reply) as probe:
                self.assertEqual(bench.kv_go_supported('go'), supported)
                self.assertEqual(probe.call_args.kwargs['env']['GOTOOLCHAIN'], 'local')
        with mock.patch.object(bench, 'command', side_effect=OSError):
            self.assertFalse(bench.kv_go_supported('go'))

    def test_kv_selection_defaults_and_explicit_requests(self):
        bench = benchmark_programs
        all_names = tuple(bench.WORKLOADS)
        stdin = tuple(name for name in all_names if name != 'kv')
        for host, proc, go, problem in [('win32', False, True, 'POSIX'),
                                        ('linux', False, True, '/proc/self/fd'),
                                        ('linux', True, False, 'Go 1.25'),
                                        ('linux', True, True, None),
                                        ('darwin', False, True, None)]:
            with (self.subTest(host=host, proc=proc, go=go),
                  mock.patch.object(bench.sys, 'platform', host),
                  mock.patch.object(Path, 'is_dir', return_value=proc),
                  mock.patch.object(bench, 'kv_go_supported', return_value=go) as probe,
                  mock.patch.object(bench.sys, 'stderr') as errors):
                self.assertEqual(bench.select_workloads(['sort'], 'go'), ('sort',))
                probe.assert_not_called()
                if problem:
                    self.assertEqual(bench.select_workloads(None, 'go'), stdin)
                    self.assertIn('Skipping kv', str(errors.write.call_args_list))
                    for explicit in (['kv'], all_names):
                        with self.assertRaisesRegex(SystemExit, 'Cannot run kv: .*' + problem):
                            bench.select_workloads(explicit, 'go')
                else:
                    self.assertEqual(bench.select_workloads(None, 'go'), all_names)
                    self.assertEqual(bench.select_workloads(['kv'], 'go'), ('kv',))
                    errors.write.assert_not_called()

    def test_application_competitor_commands(self):
        bench = benchmark_programs
        tools = {name: name for name in ('clang', 'rustc', 'go', 'zig')}
        for name in ('log-summary', 'config-check', 'kv'):
            self.assertIn(name, bench.WORKLOADS)
            commands = bench.build_commands(name, Path('results'), tools)
            self.assertEqual(set(commands), {*bench.NATIVE, *bench.WASM, 'unified-debug', 'zig'})
            app = bench.ROOT / 'applications' / name.replace('-', '_') / 'main.crk'
            self.assertIn(str(app), commands['unified-release'])
            for key, suffix in (('c', 'c'), ('rust', 'rs'), ('go', 'go'), ('zig', 'zig')):
                source = bench.ROOT / 'benchmarks/programs' / name / ('main.' + suffix)
                self.assertTrue(source.is_file(), source)
                self.assertIn(str(source), commands[key])
            self.assertIn('ReleaseSafe', commands['zig'])
            self.assertIn('overflow-checks=yes', commands['rust'])

    def test_kv_runs_reset_the_store_and_check_every_file_outside_the_timer(self):
        bench = benchmark_programs
        case = bench.kv_case('rewrite', {b'a': b'1'}, b'set a 2\nget a\n')
        initial = bench.kv_oracle.store({b'a': b'1'})
        updated = initial + bench.kv_oracle.record(b'a', b'2')
        expected = {'s.kv': bench.digest(updated)}
        self.assertEqual(case.metadata()['expected_final_files'], expected)
        self.assertEqual(case.metadata()['files'], {'s.kv': bench.digest(initial)})

        def launch(args, *, cwd, input, **options):
            self.assertEqual(args[-2:], ['s.kv', 'batch'])
            self.assertEqual(input, case.data)
            store = Path(cwd) / 's.kv'
            self.assertEqual(store.read_bytes(), initial)
            store.write_bytes(updated)
            if leave_lock:
                (Path(cwd) / 's.kv.lock').write_bytes(b'')
            return mock.Mock(returncode=0, stdout=b'2\n', stderr=b'')

        with mock.patch.object(bench.subprocess, 'run', side_effect=launch):
            leave_lock = False
            with mock.patch.object(bench.time, 'perf_counter_ns', side_effect=[0, 1000000, 4000000, 9000000]):
                result, times = bench.execute(Path('out'), 'go', case, {})
            self.assertEqual(times['process_ms'], 3)
            self.assertEqual(result['final_files'], expected)
            leave_lock = True
            with self.assertRaisesRegex(ValueError, 's.kv.lock'):
                bench.execute(Path('out'), 'go', case, {})

    def test_kv_stdout_is_compact_but_checked_byte_for_byte(self):
        bench = benchmark_programs
        data = b'x' * 8192
        case = bench.kv_case('reply', {b'k': data}, b'get k\n')
        expected = {'bytes': len(data) + 1, 'sha256': bench.digest(data + b'\n')}
        metadata = case.metadata()
        self.assertEqual(metadata['expected_stdout'], expected)
        reply = mock.Mock(returncode=0, stdout=case.stdout, final_files=metadata['expected_final_files'], process_ms=1)
        with mock.patch.object(bench, 'run_case', return_value=reply):
            result, _ = bench.execute(Path('out'), 'go', case, {})
            self.assertEqual(result['stdout'], expected)
            self.assertLess(len(json.dumps([result, metadata])), 1024)
            reply.stdout = data + b'!'
            with self.assertRaisesRegex(ValueError, 'go/reply: expected'):
                bench.execute(Path('out'), 'go', case, {})
        self.assertEqual(Case('plain', b'', b'text').metadata()['expected_stdout'], 'text')

    def test_kv_missing_store_requires_an_empty_directory(self):
        bench = benchmark_programs
        case = bench.kv_case('no-store', None, b'', 'list')
        self.assertEqual(case.metadata()['expected_final_files'], {})
        self.assertNotIn('expected_final_files', Case('other', b'', b'').metadata())
        reply = mock.Mock(returncode=2, stdout=b'', final_files={}, process_ms=1)
        with mock.patch.object(bench, 'run_case', return_value=reply):
            self.assertEqual(bench.execute(Path('out'), 'zig', case, {})[0]['final_files'], {})
            reply.final_files = {'s.kv': bench.digest(b'')}
            with self.assertRaisesRegex(ValueError, 'final files'):
                bench.execute(Path('out'), 'zig', case, {})

    def test_kv_wasm_reports_file_effects_and_valid_consumption(self):
        bench = benchmark_programs
        for script, status in ((b'set a 1\nget a\n', 0), (b'get absent\n', 1), (b'set a 1\nlist\nget a\n', 2)):
            case = bench.kv_case('batch', {}, script)
            self.assertEqual(case.status, status)
            files = case.metadata()['expected_final_files']
            consumed = len(b'set a 1\nlist\n') if status == 2 else len(script)
            invalid_counts = [-1, len(script) + 1, True, 0.5]
            if status != 2:
                invalid_counts.append(0)
            metrics = {'status': status, 'stdout_base64': base64.b64encode(case.stdout).decode(),
                       'consumed_bytes': consumed, 'guest_ms': 4}
            for key in bench.WASM:
                reply = mock.Mock(returncode=0, stdout=json.dumps(metrics), process_ms=5, final_files=files)
                with self.subTest(key=key, status=status), mock.patch.object(bench, 'run_case', return_value=reply) as run:
                    result, times = bench.execute(Path('out'), key, case, {'node': 'node'})
                    self.assertEqual(run.call_args.args[0][-1], '--')
                    self.assertEqual(result['consumed_bytes'], consumed)
                    self.assertEqual(result['final_files'], files)
                    self.assertEqual(times, {'guest_ms': 4, 'process_ms': 5})
                    reply.final_files = {}
                    with self.assertRaisesRegex(ValueError, 'final files'):
                        bench.execute(Path('out'), key, case, {'node': 'node'})
                    reply.final_files = files
                    for invalid in invalid_counts:
                        reply.stdout = json.dumps({**metrics, 'consumed_bytes': invalid})
                        with self.assertRaisesRegex(ValueError, 'input not fully read'):
                            bench.execute(Path('out'), key, case, {'node': 'node'})

    def test_config_diagnostics_and_wasm_consumption(self):
        bench = benchmark_programs
        case = bench.config_case('invalid', b'\n ?')
        self.assertEqual((case.status, case.stdout, case.stderr), (1, b'2:2: unexpected character\n', b''))
        with mock.patch.object(bench.config_oracle, 'INPUT_LIMIT', 2):
            limit = bench.config_case('too-large', case.data)
        self.assertEqual(limit.metadata()['expected_stderr'], 'config_check: input is larger than 4 MiB\n')
        native = mock.Mock(returncode=1, stdout=case.stdout, stderr=b'')
        with mock.patch.object(bench, 'run_case', return_value=native):
            for key in (*bench.NATIVE, 'zig', 'unified-debug'):
                result, _ = bench.execute(Path('out'), key, case, {})
                self.assertEqual(result['stderr'], '')
            native.stderr = b'unexpected extra output'
            with self.assertRaisesRegex(ValueError, 'expected stderr'):
                bench.execute(Path('out'), 'go', case, {})
        metrics = {'status': 2, 'stdout_base64': '', 'consumed_bytes': len(limit.data)}
        wasm = mock.Mock(returncode=0, stdout=json.dumps(metrics), stderr=limit.stderr)
        with mock.patch.object(bench, 'run_case', return_value=wasm):
            for key in bench.WASM:
                result, _ = bench.execute(Path('out'), key, limit, {'node': 'node'})
                self.assertEqual(result['consumed_bytes'], len(limit.data))
                self.assertEqual(result['stderr'], limit.stderr.decode())
            wasm.stdout = json.dumps({**metrics, 'consumed_bytes': len(limit.data) - 1})
            with self.assertRaisesRegex(ValueError, 'input not fully read'):
                bench.execute(Path('out'), 'direct-wasm', limit, {'node': 'node'})

    def test_log_summary_native_cli_gate(self):
        bench = benchmark_programs
        sample = Case('medium', b'log', b'report')
        commands = ['c', 'go', *bench.WASM]

        def execute(args, case, timeout):
            if case.name == 'named-file':
                self.assertEqual(dict(case.files)[case.args[0]], sample.data)
                self.assertIn(' ', case.args[0])
                self.assertNotEqual(case.data, sample.data)
                return mock.Mock(returncode=0, stdout=b'report', stderr=b'')
            if case.name == 'usage':
                self.assertEqual(len(case.args), 2)
                error = b'usage: log_summary [FILE]'
            else:
                self.assertEqual(case.files, ())
                error = b'No such file or directory'
            return mock.Mock(returncode=1, stdout=b'', stderr=b'log_summary: ' + error + b'\n')

        with mock.patch.object(bench, 'run_case', side_effect=execute) as run:
            checks = bench.validate_log_cli(Path('out'), commands, sample)
        self.assertEqual(run.call_count, 6)
        self.assertEqual(set(checks), {'named-file', 'missing-file', 'usage'})
        for check in checks.values():
            self.assertEqual(set(check['results']), {'c', 'go'})
        for status, output, error in ((0, b'', b''), (1, b'', b''), (1, b'leak', b'log_summary: missing')):
            responses = [mock.Mock(returncode=0, stdout=b'report', stderr=b''),
                         mock.Mock(returncode=status, stdout=output, stderr=error)]
            with mock.patch.object(bench, 'run_case', side_effect=responses), self.assertRaises(ValueError):
                bench.validate_log_cli(Path('out'), ['rust'], sample)

    def test_exit_status_and_entire_stdout_are_mandatory(self):
        case = Case('invalid', b'?', b'error\n', 1)
        check_outcome(case, 1, b'error\n', 'test')
        for status, output in [(0, b'error\n'), (1, b'error'), (1, b'error\nextra')]:
            with self.assertRaises(ValueError):
                check_outcome(case, status, output, 'test')
        self.assertEqual(summarize([5, 1, 2]), {'median_ms': 2, 'samples_ms': [5, 1, 2]})

    def timed_runs(self, workload, zig='zig'):
        runs = []
        def execute(dest, key, case, tools):
            runs.append((case.name, key))
            return {}, {'process_ms': float(len(runs))}
        cases = [Case(name, b'', b'') for name in ('empty', 'small', 'medium', 'large')]
        orders = {}
        with mock.patch.object(benchmark_programs, 'execute', execute):
            result = benchmark_programs.runtimes(Path(workload), cases, {'zig': zig}, 5, orders=orders)
        for size in benchmark_programs.SIZES:
            for group, keys in [('native', benchmark_programs.NATIVE), ('wasm', benchmark_programs.WASM)]:
                sample_order = [key for name, key in runs if name == size and (key in keys or group == 'native' and key == 'zig')]
                rounds = orders[size][group]
                self.assertEqual(sample_order[len(rounds[0]):], [key for row in rounds for key in row])
        return runs, result

    def test_timed_runs_never_mix_sizes_or_kinds(self):
        for zig in ('zig', None):
            native = {*benchmark_programs.NATIVE, *(['zig'] if zig else [])}
            runs, result = self.timed_runs('json', zig)
            start = 0
            for size in benchmark_programs.SIZES:
                for runners, rounds in ((native, benchmark_programs.NATIVE_ROUNDS[size]), ({*benchmark_programs.WASM}, 5)):
                    with self.subTest(size=size, runners=runners):
                        # Each runner gets one unmeasured run of this size first.
                        block = runs[start:start + (1 + rounds) * len(runners)]
                        start += len(block)
                        self.assertEqual({name for name, _ in block}, {size})
                        self.assertEqual({key for _, key in block[:len(runners)]}, runners)
                        orders = [tuple(key for _, key in block[i:i + len(runners)])
                                  for i in range(len(runners), len(block), len(runners))]
                        self.assertEqual(len(orders), rounds)
                        for order in orders: self.assertEqual({*order}, runners)
                        for before, after in zip(orders, orders[1:]): self.assertNotEqual(before, after)
                        for key in runners: self.assertEqual(len(result[size][key]['process_ms']['samples_ms']), rounds)
            self.assertEqual(start, len(runs))

    def test_every_program_gets_orders_of_its_own_that_repeat(self):
        self.assertEqual(self.timed_runs('json')[0], self.timed_runs('json')[0])
        self.assertNotEqual(self.timed_runs('json')[0], self.timed_runs('sort')[0])

    def test_paired_application_timings_use_matching_clocks(self):
        def runner(process, guest=None):
            data = {'process_ms': summarize(process)}
            if guest:
                data['guest_ms'] = summarize(guest)
            return data
        runtime = {'large': {'c': runner([5, 10, 15]), 'unified-release': runner([10, 20, 30]),
                             'clang-wasm': runner([80, 90, 100], [2, 4, 6]),
                             'direct-wasm': runner([80, 90, 100], [1, 2, 3])}}
        comparisons = benchmark_programs.paired_timings('log-summary', runtime)
        native = comparisons['large']['unified-release']
        self.assertEqual((native['reference'], native['interval95']), ('c', [2.0, 2.0]))
        wasm = comparisons['large']['direct-wasm']
        self.assertEqual((wasm['reference'], wasm['interval95']), ('clang-wasm', [0.5, 0.5]))
        report = {'native_rounds': {'large': 3}, 'samples': 3, 'workloads': {
            'log-summary': {'runtime': runtime, 'paired': comparisons, 'build': {}}
        }}
        summary = '\n'.join(competitor_summary.programs(report))
        self.assertIn('2.000–2.000', summary)
        self.assertIn('0.500–0.500', summary)

    def test_summary_reports_paired_ratios_with_their_spread(self):
        self.assertEqual(competitor_summary.paired([2, 3, 8, 5], [1, 2, 2, 5]), '1.75x [1.38–2.50]')
        self.assertEqual(competitor_summary.paired(None, [1]), '—')


class CompetitorCoverageTests(unittest.TestCase):
    def setUp(self):
        bench = benchmark_programs
        self.report = {'complete': True, 'native_rounds': bench.NATIVE_ROUNDS, 'samples': 5, 'workloads': {}}
        for name in bench.WORKLOADS:
            runtime = {}
            for size, rounds in bench.NATIVE_ROUNDS.items():
                cells = {key: {'process_ms': summarize([2.0] * rounds)} for key in (*bench.NATIVE, 'zig')}
                cells.update({key: {'guest_ms': summarize([1.0] * 5)} for key in bench.WASM})
                runtime[size] = cells
            self.report['workloads'][name] = {'runtime': runtime, 'build': {}}

        names = [*bench.SIZES, 'good', 'wrong-types', 'columns', 'duplicates', 'bad-utf8-string', 'depth-over',
                 'many-problems', 'at-limit', 'too-large', *(f'random-{i}' for i in range(24))]
        case = bench.config_case('invalid', b'?')
        self.report['inputs'] = {'config-check': {name: case.metadata() for name in names}}
        self.report['workloads']['config-check']['checks'] = {
            name: {key: {'status': case.status, 'stdout': case.stdout.decode(), 'stderr': '', 'consumed_bytes': 1}
                   for key in (*bench.NATIVE, 'unified-debug', 'zig', *bench.WASM)} for name in names
        }

        # Exercise the report contract without generating million-line timing inputs.
        cases = [bench.kv_case(name, {}, b'set a 1\nget a\n') for name in (*bench.SIZES, 'longest-value')]
        cases.extend([bench.kv_case('list', {b'a': b'1'}, b'', 'list'),
                      bench.kv_case('empty', {}, b''),
                      bench.kv_case('no-final-newline', {}, b'set a 1'),
                      bench.kv_case('missing', {}, b'get a\n'),
                      bench.kv_case('bad-line', {}, b'set a 1\nlist\nget a\n'),
                      bench.kv_case('bad-key', {}, b'get a\tb\n'),
                      bench.kv_case('no-store', None, b'', 'list'),
                      bench.kv_case('usage', None, b'', 'drop')])
        self.report['inputs']['kv'] = {case.name: case.metadata() for case in cases}
        self.report['workloads']['kv']['checks'] = {
            case.name: {key: {'status': case.status, 'stdout': {'bytes': len(case.stdout), 'sha256': bench.digest(case.stdout)},
                              'final_files': case.metadata()['expected_final_files'], 'consumed_bytes': len(case.data)}
                        for key in (*bench.NATIVE, 'unified-debug', 'zig', *bench.WASM)} for case in cases
        }

    def test_kv_report_requires_every_port_and_the_exact_file_outcome(self):
        checks = self.report['workloads']['kv']['checks']
        for name, key, change in (
                ('medium', 'unified-release', {'stdout': 'wrong'}),
                ('missing', 'unified-debug', {'status': 0}),
                ('bad-line', 'rust', {'final_files': {}}),
                ('empty', 'zig', {'final_files': {'s.kv': '0' * 64}}),
                ('no-store', 'go', {'final_files': {'s.kv': '0' * 64}}),
                ('list', 'c', {'final_files': None}),
                ('missing', 'direct-wasm', {'consumed_bytes': 0}),
                ('bad-line', 'clang-wasm', {'consumed_bytes': -1})):
            with self.subTest(name=name, key=key), mock.patch.dict(checks[name][key], change):
                with self.assertRaisesRegex(ValueError, f'kv/{name}/{key}'):
                    competitor_summary.require_complete(self.report)
        del checks['usage']['go']
        with self.assertRaisesRegex(ValueError, 'kv/usage/go'):
            competitor_summary.require_complete(self.report)

    def test_kv_summary_rejects_malformed_or_missing_stdout_even_if_engines_agree(self):
        case = self.report['inputs']['kv']['small']
        checks = self.report['workloads']['kv']['checks']['small']
        valid = case['expected_stdout']
        for bad in (None, '', {}, {'bytes': 2}, {'sha256': valid['sha256']},
                    {**valid, 'bytes': True}, {**valid, 'bytes': -1}, {**valid, 'bytes': 0},
                    {**valid, 'sha256': 'x' * 64}, {**valid, 'sha256': 'a' * 63}, {**valid, 'extra': 1}):
            case['expected_stdout'] = bad
            for check in checks.values():
                check['stdout'] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'kv/small:'):
                competitor_summary.require_complete(self.report)
        case['expected_stdout'] = valid
        for check in checks.values():
            check['stdout'] = valid
        for bad in ({**valid, 'sha256': '0' * 64}, {**valid, 'bytes': 3}, {**valid, 'bytes': 2.0}):
            with mock.patch.dict(checks['go'], {'stdout': bad}), self.assertRaisesRegex(ValueError, 'kv/small/go'):
                competitor_summary.require_complete(self.report)
        del checks['go']['stdout']
        with self.assertRaisesRegex(ValueError, 'kv/small/go'):
            competitor_summary.require_complete(self.report)

    def test_kv_report_checks_evidence_even_when_ports_agree(self):
        inputs = self.report['inputs']['kv']
        for change in ({'files': {}}, {'expected_final_files': {'s.kv': 'x' * 64}}, {'args': ['s.kv', 'list']}):
            with self.subTest(change=change), mock.patch.dict(inputs['small'], change):
                with self.assertRaisesRegex(ValueError, 'kv/small:'):
                    competitor_summary.require_complete(self.report)
        del inputs['no-final-newline']
        with self.assertRaisesRegex(ValueError, 'Missing kv oracle inputs'):
            competitor_summary.require_complete(self.report)

    def test_config_reports_require_every_diagnostic_and_wasm_read(self):
        checks = self.report['workloads']['config-check']['checks']
        checks['columns']['clang-wasm']['consumed_bytes'] = 0
        with self.assertRaisesRegex(ValueError, 'columns/clang-wasm: incomplete input'):
            competitor_summary.require_complete(self.report)
        checks['columns']['clang-wasm']['consumed_bytes'] = 1
        del checks['random-23']['zig']['stderr']
        with self.assertRaisesRegex(ValueError, 'random-23/zig: missing'):
            competitor_summary.require_complete(self.report)
        del self.report['inputs']['config-check']['random-23']
        with self.assertRaisesRegex(ValueError, 'Missing config-check oracle inputs'):
            competitor_summary.require_complete(self.report)

    def test_strict_program_matrix(self):
        self.assertEqual(len(self.report['workloads']), 11)
        self.assertIn('kv', competitor_summary.PR_PROGRAMS)
        competitor_summary.require_complete(self.report)
        del self.report['workloads']['binary-trees']
        del self.report['workloads']['sort']['runtime']['medium']
        cells = self.report['workloads']['log-summary']['runtime']['large']
        del cells['zig']
        cells['direct-wasm'] = {'process_ms': summarize([1.0] * 5)}
        cells['rust']['process_ms']['samples_ms'].pop()
        cells['c']['process_ms']['samples_ms'][0] = float('nan')
        with self.assertRaises(ValueError) as caught:
            competitor_summary.require_complete(self.report)
        message = str(caught.exception)
        self.assertIn('32 missing or invalid measurements', message)
        for label in ('binary-trees/small/go', 'sort/medium/c', 'log-summary/large/zig',
                      'log-summary/large/direct-wasm/guest_ms', 'log-summary/large/rust', 'log-summary/large/c'):
            self.assertIn(label, message)

    def test_incomplete_validation_is_rejected(self):
        self.report['complete'] = False
        with self.assertRaisesRegex(ValueError, 'validation incomplete'):
            competitor_summary.require_complete(self.report)

    def test_partial_reports_allowed_unless_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp) / 'data.json', Path(tmp) / 'summary.md'
            del self.report['workloads']['sort']
            source.write_text(json.dumps(self.report))
            argv = ['summary', '--programs', str(source), '--output', str(out)]
            with mock.patch('sys.argv', argv):
                competitor_summary.main()
            self.assertIn('Blood and Goose', out.read_text())
            self.assertIn('unmeasured', out.read_text())
            with mock.patch('sys.argv', argv + ['--require-complete']):
                with self.assertRaisesRegex(SystemExit, 'sort/large/c'):
                    competitor_summary.main()
                self.assertIn('sort/large/c', out.read_text())
                source.unlink()
                with self.assertRaisesRegex(SystemExit, 'Missing programs report'):
                    competitor_summary.main()
