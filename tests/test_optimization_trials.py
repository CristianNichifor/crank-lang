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
    def test_kv_io_pair_uses_both_releases_and_keeps_unavailable_distinct(self):
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        case = programs.kv_case('medium', {}, b'set k value\nget k\n')

        def trace(program, measured, directory, timeout):
            self.assertIs(measured, case)
            self.assertEqual((directory / 'input').read_bytes(), case.data)
            if program == programs.artifact(dirs['base'], 'unified-release'):
                raise FileNotFoundError('missing strace')
            self.assertEqual(program, programs.artifact(dirs['candidate'], 'unified-release'))
            return {'pread64': 0}

        with patch('tools.bench.competitor_counts.kv_calls', side_effect=trace):
            self.assertEqual(trials.kv_io_pair(dirs, case),
                             {'base': {'unavailable': 'missing strace'}, 'candidate': {'pread64': 0}})

    def test_kv_peak_rss_alternates_fresh_stores_and_checks_each_native_process(self):
        from tools.bench import competitor_resources as resources

        dirs = {arm: Path(arm) for arm in trials.ARMS}
        programs_by_path = {programs.artifact(path, 'unified-release'): arm for arm, path in dirs.items()}
        case = programs.kv_case('medium', {}, b'set k value\nget k\n')
        calls = []

        def run(command, *, input_path, cwd, **kwargs):
            calls.append(programs_by_path[command[0]])
            self.assertEqual(tuple(command[1:]), case.args)
            self.assertEqual(input_path.read_bytes(), case.data)
            store = cwd / programs.KV_STORE
            self.assertEqual(store.read_bytes(), case.files[0][1])
            store.write_bytes(case.final_files[0][1] if wrong != 'store' else b'wrong')
            return SimpleNamespace(returncode=1 if wrong == 'status' else case.status,
                                   stdout=b'wrong' if wrong == 'stdout' else case.stdout, stderr=b'',
                                   usage={**dict.fromkeys(resources.FIELDS, 0), 'minor_page_faults': 10 * len(calls),
                                          'major_page_faults': len(calls) % 2}, peak_rss_kib=len(calls))

        with patch.object(trials, 'sys', SimpleNamespace(platform='linux')), \
                patch.object(resources.benchmark_rss, 'run_with_peak_rss', side_effect=run):
            wrong = None
            result = trials.kv_peak_rss(dirs, case)
            self.assertEqual(result['method'], resources.METHOD)
            self.assertEqual(calls, [arm for order in result['orders'] for arm in order])
            self.assertEqual(len(calls), 6)
            self.assertEqual(calls[:2], calls[2:4][::-1])
            self.assertEqual(calls[:2], calls[4:])
            for arm in trials.ARMS:
                indices = [i for i, key in enumerate(calls, 1) if key == arm]
                self.assertEqual(result['samples_kib'][arm], indices)
                self.assertEqual(result['minor_page_faults'][arm], [10 * i for i in indices])
                self.assertEqual(result['major_page_faults'][arm], [i % 2 for i in indices])
            for wrong, message in [('stdout', 'stdout differs'), ('status', 'expected status'),
                                   ('store', 'expected final files')]:
                with self.assertRaisesRegex(ValueError, message):
                    trials.kv_peak_rss(dirs, case)

    def test_kv_peak_rss_omits_partial_samples_on_unavailable_hosts(self):
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        case = programs.kv_case('large', {}, b'')
        with patch('tools.bench.competitor_counts.resource_sample',
                   side_effect=[{'peak_rss_kib': 1024, 'minor_page_faults': 3, 'major_page_faults': 0},
                                FileNotFoundError('missing collector')]) as run:
            with patch.object(trials, 'sys', SimpleNamespace(platform='darwin')):
                self.assertIn('Linux wait4', trials.kv_peak_rss(dirs, case)['unavailable'])
                run.assert_not_called()
            with patch.object(trials, 'sys', SimpleNamespace(platform='linux')):
                result = trials.kv_peak_rss(dirs, case)
                self.assertEqual(set(result), {'unavailable'})
                self.assertIn('missing collector', result['unavailable'])

    def test_compaction_requires_exact_sorted_image_even_for_equivalent_stores(self):
        adjacent, disordered = trials.compact_cases(4)
        oracle = programs.kv_oracle
        rows = {b'k%06d' % i: b'value-%06d' % i for i in range(4)}
        for case, order in ((adjacent, rows), (disordered, reversed(rows))):
            self.assertEqual(case.args, (programs.KV_STORE, 'compact'))
            initial = case.files[0][1]
            self.assertTrue(initial.endswith(b''.join(oracle.record(key, rows[key]) for key in order)))
            self.assertEqual(oracle._read_fixture(initial), rows)
            self.assertEqual(case.final_files, ((programs.KV_STORE, oracle.store(rows)),))
            with self.assertRaisesRegex(ValueError, 'final files'):
                programs.check_files(case, SimpleNamespace(final_files=case.metadata()['files']), 'kv')

    def test_kv_boundary_logs_differ_by_one_stale_byte_and_replay_identically(self):
        oracle = programs.kv_oracle
        kept, slid = trials.kv_window_cases(4096, 2)
        self.assertEqual([len(c.files[0][1]) for c in (kept, slid)], [4096 - 16, 4096 - 15])
        self.assertEqual(kept.data, slid.data)
        self.assertEqual(kept.stdout, slid.stdout)
        before, after = kept.stdout.splitlines()
        self.assertNotEqual(before, after)
        for case in (kept, slid):
            self.assertEqual(case.args, (programs.KV_STORE, 'batch'))
            initial, final = case.files[0][1], case.final_files[0][1]
            self.assertEqual(oracle._read_fixture(initial), {b'meter/latest': before})
            self.assertEqual(oracle._read_fixture(final), {b'meter/latest': after})
            self.assertTrue(final.startswith(initial))
        self.assertEqual(kept.final_files[0][1][4080:], slid.final_files[0][1][4081:])

    def test_compaction_pairs_and_traces_are_native_only(self):
        compact = list(trials.compact_cases(4))
        windows = list(trials.kv_window_cases(4096, 2))
        batch = {key: programs.kv_case(key, {}, b'') for key in (*trials.EDGES['kv'], 'large')}
        memory = [{'samples_kib': {'base': [512, 512, 768], 'candidate': [384, 640, 384]}},
                  {'samples_kib': {'base': [2048, 1024, 1024], 'candidate': [0, 1152, 1152]}},
                  {'unavailable': 'missing collector'},
                  {'samples_kib': {'base': [4096, 3072, 3072], 'candidate': [4096, 4224, 4224]}},
                  {'samples_kib': {'base': [3072, 3072, 3328], 'candidate': [3072, 2048, 3072]}}]
        for sample in memory:
            if 'samples_kib' in sample:
                sample['minor_page_faults'] = {'base': [12, 9, 10], 'candidate': [17, 15, 11]}
                sample['major_page_faults'] = {'base': [0, 0, 3], 'candidate': [1, 0, 2]}
        calls = {arm: {'pread64': n} for arm, n in zip(trials.ARMS, (7, 4))}
        with tempfile.TemporaryDirectory() as work, patch.object(trials.shutil, 'which', side_effect=str), \
                patch.object(trials, 'revision', return_value='before'), \
                patch.object(programs, 'system_info', return_value={'git_head': 'after', 'cpu': 'test'}), \
                patch.object(trials, 'trial_cases', return_value=batch), \
                patch.object(trials, 'focused_cases', return_value=[]), \
                patch.object(trials, 'kv_window_cases', return_value=windows), \
                patch.object(trials, 'compact_cases', return_value=compact), \
                patch.object(trials, 'build', return_value={}), \
                patch.object(programs, 'execute', return_value=({}, {'process_ms': 2, 'guest_ms': 1})), \
                patch.object(trials, 'kv_peak_rss', side_effect=memory) as rss, \
                patch.object(trials, 'kv_io_pair', return_value=calls) as trace:
            output = Path(work)
            trials.run(output, 'kv', output)
            record = json.loads((output / 'paired.json').read_text())['workloads']['kv']
            self.assertEqual([call.args[1] for call in trace.call_args_list], [batch['medium'], *compact])
            self.assertEqual(record['compact_io_calls'], {case.name: calls for case in compact})
            self.assertEqual([call.args[1] for call in rss.call_args_list],
                             [batch['small'], batch['medium'], batch['large'], *windows])
            self.assertEqual(record['peak_rss'], dict(zip((*programs.SIZES, *trials.KV_WINDOW_CASES), memory)))
            summary = (output / 'summary.md').read_text()
            self.assertIn('pread64 4', summary)
            self.assertIn('| small | 512 | 384 | -128 | 10 | 15 | 0 | 1 |', summary)
            self.assertEqual(summary.count('| 10 | 15 | 0 | 1 |'), 4)
            self.assertIn('| medium | 1,024 | 1,152 | +128 |', summary)
            self.assertIn('| large | unavailable | — | — |', summary)
            self.assertIn('large — missing collector', summary)
            self.assertIn('4,080 and 4,081 byte logs', summary)
            self.assertIn('+0 on base and +1,152 on candidate', summary)
            self.assertEqual(record['window_peak_delta_kib'], {'base': 0, 'candidate': 1152})
            for case in windows:
                self.assertEqual(record['inputs'][case.name]['store_bytes'], len(case.files[0][1]))
                for cell in record['engines'].values():
                    self.assertNotIn(case.name, cell['checks'])
                    self.assertNotIn(case.name, cell['other_sizes'])
            for case in compact:
                self.assertEqual(record['inputs'][case.name], case.metadata())
                for engine, cell in record['engines'].items():
                    self.assertEqual(case.name in cell['checks'], engine == 'unified-release')
                    self.assertEqual(case.name in cell['other_sizes'], engine == 'unified-release')

    def test_selects_each_affected_cell_once(self):
        config = 'applications/config_check/main.crk'
        direct = 'crank_lang/backends/direct_wasm/direct_wasm.py'
        self.assertEqual(trials.scope_for([config]), 'config')
        self.assertEqual(trials.scope_for([direct]), 'direct+cross')
        self.assertEqual(trials.scope_for([config, direct]), 'config+direct+cross')
        for path in trials.CROSS_PATHS:
            self.assertEqual(trials.scope_for([path]), 'direct+cross' if path in trials.DIGIT_PATHS else 'cross')
        for path in trials.NBODY_PATHS:
            suffix = '+cross' if path.endswith('backend.py') else ''
            self.assertEqual(trials.scope_for([path]), 'nbody' + suffix)
            self.assertEqual(trials.scope_for([path, config, direct]), 'config+direct+nbody+cross')
            self.assertEqual(trials.scope_for([path, config, direct, *trials.KV_PATHS]), 'config+direct+nbody+kv+cross')
            self.assertEqual(trials.scope_for([path, config, direct, *trials.KV_PATHS, *trials.SCAN_PATHS,
                                               *trials.SORT_PATHS, trials.PACKET_PATH]), 'all')
            self.assertEqual(trials.scope_for([path, config]), 'config+nbody' + suffix)
            self.assertEqual(trials.scope_for([path, direct]), 'direct+nbody+cross')
        for path in trials.DIGIT_PATHS:
            self.assertEqual(trials.scope_for([path]), 'direct+cross' if path in trials.CROSS_PATHS else 'direct')
        for path in trials.SORT_PATHS:
            self.assertEqual(trials.scope_for([path]), 'sort')
            self.assertEqual(trials.scope_for([direct, path]), 'direct+sort+cross')
        for path in trials.SCAN_PATHS:
            self.assertEqual(trials.scope_for([path]), 'scan+cross')
            self.assertEqual(trials.scope_for([direct, path]), 'direct+scan+cross')
        for path in trials.HARNESS:
            self.assertEqual(trials.scope_for([path]), 'all')
        for path in trials.KV_PATHS:
            self.assertEqual(trials.scope_for([path]), 'kv')
            self.assertEqual(trials.scope_for([path, direct]), 'direct+kv+cross')
        with self.assertRaises(ValueError):
            trials.scope_for(['applications/kv/export.crk'])
        with self.assertRaises(ValueError):
            trials.scope_for(['applications/config_check/oracle.py', 'applications/log_summary/checks.crk'])

        def cells(scope):
            return [(name, key) for name, keys in trials.engines(scope).items() for key in keys]

        self.assertEqual(cells('config'), [('config-check', key) for key in ('unified-release', *programs.WASM)])
        self.assertEqual(cells('direct'), [(name, 'direct-wasm') for name in ('config-check', 'log-summary', 'group-by',
                                                                 'split-once', 'word-count', 'kv', 'sort', 'expressions')])
        self.assertEqual(cells('cross'), [(name, key) for name in ('group-by', 'binary-trees', 'hash-mix',
                                                                       'log-summary', 'split-once', 'sort', 'nbody')
                                         for key in ('unified-release', *programs.WASM)])
        self.assertEqual(cells('sort'), [('sort', key) for key in ('unified-release', *programs.WASM)])
        self.assertEqual(cells('nbody'), [('nbody', 'unified-release')])
        self.assertEqual(cells('kv'), [('kv', key) for key in ('unified-release', *programs.WASM)])
        self.assertEqual(cells('scan'), [(name, key) for name in ('word-count', 'log-summary', 'split-once')
                                         for key in ('unified-release', *programs.WASM)])
        for scope in trials.SCOPES:
            parts = trials.GROUPS if scope == 'all' else scope.split('+')
            self.assertCountEqual(cells(scope), {item for part in parts for item in cells(part)})

    def test_workflow_only_triggers_for_trial_inputs(self):
        workflow = (programs.ROOT / trials.WORKFLOW).read_text()
        paths = workflow.split('    paths:\n', 1)[1].split('permissions:', 1)[0]
        self.assertEqual([line.strip().removeprefix('- ') for line in paths.splitlines()],
                         [*trials.HARNESS, 'applications/config_check/*.crk',
                          'crank_lang/backends/direct_wasm/**', *trials.SORT_PATHS, *dict.fromkeys((*trials.DIGIT_PATHS, *trials.CROSS_PATHS)),
                          *trials.NBODY_PATHS, *trials.KV_PATHS, *trials.SCAN_PATHS, trials.PACKET_PATH])
        self.assertIn("if: steps.select.outputs.scope != 'direct'", workflow)
        self.assertIn('ubuntu-24.04-arm', workflow)
        self.assertIn('scope=cross', workflow)
        self.assertIn("matrix.arch == 'arm64' && '-arm64'", workflow)
        self.assertNotIn('ci_bootstrap.sh', workflow)

    def test_word_fold_compares_candidate_against_its_own_control(self):
        names = (*trials.EDGES['word-count'], 'large')
        cases = {name: programs.Case(name, b'word', b'1') for name in names}
        focused = programs.Case('extra', b'word word', b'2', stderr=b'')
        builds, calls = [], []

        def build(args, *, cwd, check, timeout):
            builds.append((args, cwd))
            (Path(args[-1]) / 'module.wasm').write_bytes(bytes([len(builds)]))

        def execute(directory, engine, case, tools):
            calls.append((directory, case))
            return {}, {'guest_ms': 4 if directory.name == 'without-lt-one' else 2}

        with tempfile.TemporaryDirectory() as work, patch.object(trials.shutil, 'which', side_effect=str), \
                patch.object(trials, 'revision', return_value='before'), \
                patch.object(programs, 'system_info', return_value={'git_head': 'after', 'cpu': 'test'}), \
                patch.object(trials, 'engines', return_value={'word-count': ('direct-wasm',)}), \
                patch.object(trials, 'trial_cases', return_value=cases), \
                patch.object(trials, 'focused_cases', return_value=[focused]), \
                patch.object(trials.subprocess, 'run', side_effect=build), \
                patch.object(programs, 'execute', side_effect=execute):
            output = Path(work)
            trials.run(output, 'direct', output)
            self.assertEqual([tree for args, tree in builds], [output, programs.ROOT, programs.ROOT])
            self.assertEqual(builds[1][0][2:-1], builds[2][0][3:-1])
            self.assertEqual(builds[2][0][1:3], ['-c', trials.WITHOUT_LT_ONE])
            compile(trials.WITHOUT_LT_ONE, '<control>', 'exec')
            self.assertEqual((output / 'word-count-fold-base.wasm').read_bytes(), bytes([3]))
            self.assertEqual((output / 'word-count-fold-candidate.wasm').read_bytes(), bytes([2]))
            report = json.loads((output / 'paired.json').read_text())
            record = report['workloads']['word-count']
            self.assertEqual(record['engines']['direct-wasm']['median_ratio'], 1)
            self.assertEqual(record['lt_one']['median_ratio'], 0.5)
            self.assertEqual(set(record['lt_one']['checks']), {*names, 'extra'})
            self.assertEqual(record['lt_one']['other_sizes']['extra']['ratios'], [0.5] * 10)
            self.assertTrue(all(case is cases[case.name] for _, case in calls))
            self.assertIn('Both Direct Wasm builds use `after`', trials.summary(report))
            record['lt_one']['builds']['base'] = record['lt_one']['builds']['candidate']
            self.assertIn('modules are identical', trials.summary(report))

    def test_tree_input_oracles_and_host_specific_comparison(self):
        cases = trials.trial_cases('binary-trees')
        self.assertEqual(set(cases), {case.name for case in programs.binary_trees()})
        self.assertEqual(cases['too-small'].status, 1)
        self.assertEqual(cases['odd'].stdout, programs.binary_trees_output(5))
        with patch.object(trials.subprocess, 'check_output', return_value='  Model name: Neoverse\n'):
            self.assertEqual(trials.cpu_model(), 'Neoverse')
        with patch.object(trials.subprocess, 'check_output', side_effect=FileNotFoundError):
            self.assertIsNone(trials.cpu_model())
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        def execute(dest, engine, case, tools):
            return {}, {'guest_ms': 4 if engine == 'clang-wasm' or dest.name == 'base' else 3}
        with patch.object(programs, 'execute', side_effect=execute):
            cells = {key: trials.trial('binary-trees', key, cases, dirs, {}) for key in programs.WASM}
        report = {'host': {'git_head': 'new', 'cpu': 'Neoverse', 'architecture': 'aarch64'},
                  'base_sha': 'old', 'workloads': {'binary-trees': {'engines': cells}}, 'complete': True}
        summary = trials.summary(report)
        self.assertIn('aarch64 on Neoverse', summary)
        self.assertIn('| binary-trees | base | 4.000 | 4.000 | 1.000 |', summary)
        self.assertIn('| binary-trees | candidate | 3.000 | 4.000 | 0.750 |', summary)
        for engine, cell in cells.items():
            cell['builds'] = {'base': {'bytes': 100, 'sha256': 'a'},
                              'candidate': {'bytes': 100, 'sha256': 'a' if engine == 'clang-wasm' else 'b'}}
        summary = trials.summary(report)
        self.assertIn('| binary-trees | clang-wasm | 100 | 100 | identical |', summary)
        self.assertIn('| binary-trees | direct-wasm | 100 | 100 | different |', summary)
        del cells['direct-wasm']
        self.assertNotIn('Direct/Clang', trials.summary(report))

    def test_cross_host_large_pairs_keep_independent_seeds_and_full_samples(self):
        report = {'host': {'git_head': 'new'}, 'base_sha': 'old', 'workloads': {}, 'complete': True}
        case = programs.Case('large', b'3', b'answer')
        with patch.object(programs, 'execute', return_value=({}, {'guest_ms': 1})) as execute:
            for name in trials.CROSS_HOST:
                pair = trials.candidate_engine_pair(name, Path('candidate'), case, {})
                self.assertIn(f'/{name}/large/', pair['seed'])
                self.assertEqual(len(pair['ratios']), 10)
                report['workloads'][name] = {'engines': {}, 'candidate_engine_pair': pair}
            self.assertEqual(execute.call_count, len(trials.CROSS_HOST) * 20)
        summary = trials.summary(report)
        for name in trials.CROSS_HOST:
            self.assertIn(f'| {name} | 1.000 | 1.000–1.000 | 0/10 |', summary)

    def test_hash_mix_uses_standard_valid_and_invalid_counts(self):
        with patch.object(programs, 'hash_mix_output', side_effect=lambda n: str(n).encode()):
            cases = trials.trial_cases('hash-mix')
            self.assertEqual(set(cases), {case.name for case in programs.hash_mix()})
        self.assertEqual(cases['too-large'].status, 1)
        self.assertEqual(cases['zero'].stdout, b'0')
        self.assertEqual(cases['large'].stdout, b'2000000')

    def test_tree_engine_pair_uses_only_the_candidate_and_reverses_order(self):
        calls = []
        case = trials.trial_cases('binary-trees')['large']

        def execute(directory, engine, actual, tools):
            self.assertEqual(directory, Path('candidate'))
            self.assertIs(actual, case)
            calls.append(engine)
            return {}, {'guest_ms': 4 if engine == 'clang-wasm' else 6, 'process_ms': 100}

        with patch.object(programs, 'execute', side_effect=execute):
            pair = trials.candidate_engine_pair('binary-trees', Path('candidate'), case, {})
        self.assertEqual(pair['orders'].count(('clang-wasm', 'direct-wasm')), 5)
        self.assertEqual(pair['orders'].count(('direct-wasm', 'clang-wasm')), 5)
        self.assertEqual(calls, [engine for order in pair['orders'] for engine in order])
        self.assertEqual(pair['ratios'], [1.5] * 10)
        report = {'host': {'git_head': 'new', 'cpu': 'Neoverse', 'architecture': 'aarch64'},
                  'base_sha': 'old', 'workloads': {'binary-trees': {'engines': {}, 'candidate_engine_pair': pair}},
                  'complete': True}
        self.assertIn('| 1.500 | 1.500–1.500 | 0/10 |', trials.summary(report))

    def test_tree_engine_pair_rejects_bad_output_on_a_late_round(self):
        case = trials.trial_cases('binary-trees')['large']
        calls = []

        def run(args, actual, *, timeout):
            calls.append(actual)
            output = actual.stdout if len(calls) < 20 else b'incorrect'
            metrics = {'guest_ms': 1, 'status': 0, 'stdout_base64': base64.b64encode(output).decode(),
                       'consumed_bytes': len(actual.data)}
            return SimpleNamespace(returncode=0, stdout=json.dumps(metrics).encode(), stderr=b'')

        with patch.object(programs, 'run_case', side_effect=run):
            with self.assertRaises(ValueError):
                trials.candidate_engine_pair('binary-trees', Path('candidate'), case, {'node': 'node'})
        self.assertEqual(len(calls), 20)

    def test_every_workload_checks_and_pairs_all_standard_sizes(self):
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        for name, engines in trials.engines('all').items():
            with self.subTest(name=name), patch.object(programs, 'execute', return_value=({}, {})), \
                    patch.object(trials, 'timings', return_value={}) as timed:
                cases = {key: programs.Case(key, b'', b'') for key in (*trials.EDGES[name], 'large')}
                result = trials.trial(name, engines[0], cases, dirs, {})
                self.assertCountEqual([call.args[2].name for call in timed.call_args_list], programs.SIZES)
                self.assertTrue(set(programs.SIZES) <= result['checks'].keys())

    def test_packet_edits_pair_standard_sizes_and_check_bad_frames_on_both_revisions(self):
        path = programs.source_path('packets').relative_to(programs.ROOT).as_posix()
        self.assertEqual(trials.scope_for([path]), 'packets')
        self.assertEqual(trials.engines('packets'), {'packets': ('unified-release', *programs.WASM)})
        self.assertNotIn('packets', trials.engines('cross'))
        errors = {'short-header': b'truncated frame', 'unknown-tag': b'invalid tag',
                  'partial-payload': b'truncated frame', 'missing-checksum': b'truncated frame',
                  'bad-checksum': b'checksum mismatch'}
        # Keep the real malformed suffixes and maximum-length case, but
        # shrink random payloads so no timing-sized input is generated.
        with patch.object(programs.random.Random, 'randbytes', lambda self, n: b'x'):
            cases = trials.trial_cases('packets')
        self.assertEqual(set(cases), {*programs.SIZES, 'empty', 'zero-length', 'max-length', *errors})
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        for engine in trials.engines('packets')['packets']:
            with patch.object(programs, 'execute', return_value=({}, {})) as execute, \
                    patch.object(trials, 'timings', return_value={}) as timed:
                trials.trial('packets', engine, cases, dirs, {})
                self.assertCountEqual([c.args[2].name for c in timed.call_args_list], programs.SIZES)
                for name, message in errors.items():
                    case = cases[name]
                    self.assertEqual((case.status, case.stdout, case.stderr), (1, message + b'\n', b''))
                    for directory in dirs.values():
                        execute.assert_any_call(directory, engine, case, {})

    def test_scan_trial_boundaries_and_standard_sizes(self):
        for name, extra in [('log-summary', 'service-lanes'), ('word-count', 'invalid-tail-15'),
                            ('split-once', 'short-tails')]:
            with self.subTest(name=name), patch.dict(programs.GENERATORS, {name: lambda: []}):
                cases = trials.trial_cases(name)
                case = cases[extra]
                self.assertIn(extra, trials.EDGES[name])
                self.assertEqual(case.stderr, b'')
                if name == 'split-once':
                    self.assertEqual(case.stdout.split()[:2], [b'34', b'17'])
                    self.assertIn('wide-sums', trials.EDGES[name])
                    self.assertEqual(cases['wide-sums'].stdout, b'2 1 770 4 196350 413\n')
                elif name == 'word-count':
                    self.assertEqual((case.status, case.stdout), (1, b'error\n'))
                else:
                    self.assertIn(b'\xff', case.data)
                    self.assertIn(b'malformed lines: 20', case.stdout)

    def test_split_separator_positions_keep_byte_counts_and_sums(self):
        first, last, *misses = trials.focused_cases('split-once', repeats=1)
        self.assertEqual(len(first.data), len(last.data))
        self.assertEqual(first.stdout, b'4 0 0 128 0 15900\n')
        self.assertEqual(last.stdout, b'4 0 128 0 15900 0\n')
        focused = (first, last, *misses)
        self.assertIn('split-once', trials.NATIVE_REFERENCES)
        for engine in trials.engines('scan')['split-once']:
            with patch.object(programs, 'execute', return_value=({}, {})), patch.object(trials, 'timings') as timed:
                cases = {key: programs.Case(key, b'', b'') for key in (*trials.EDGES['split-once'], 'large')}
                cases.update({case.name: case for case in focused})
                trials.trial('split-once', engine, cases, {arm: Path(arm) for arm in trials.ARMS}, {},
                             [case.name for case in focused])
                self.assertCountEqual([c.args[2].name for c in timed.call_args_list],
                                      [*programs.SIZES, 'first-byte', 'last-byte', 'miss-8', 'miss-7-9',
                                       'miss-33', 'miss-135'])

    def test_split_misses_straddle_one_word_without_checksum_work(self):
        _, _, exact, mixed, *_ = trials.focused_cases('split-once', repeats=3)
        for case, widths in [(exact, [8, 8]), (mixed, [7, 9])]:
            self.assertEqual(len(case.data), 3 * 18 - 1)
            self.assertEqual(list(map(len, case.data.split(b'\n'))), widths * 3)
            self.assertEqual(case.data.replace(b'\n', b''), b'x' * 48)
            self.assertEqual(case.stdout, b'0 6 0 0 0 0\n')

    def test_split_iteration_and_checksum_controls_preserve_input_size(self):
        cases = {case.name: case for case in trials.focused_cases('split-once', repeats=3)}
        short, long = cases['miss-33'], cases['miss-135']
        self.assertEqual(short.data, cases['last-byte'].data.replace(b'=', b'x'))
        group = b'x'.join(short.data.split(b'\n')[:4])
        self.assertEqual(long.data, b'\n'.join([group] * 3))
        self.assertEqual(len(long.data), len(short.data))
        for case, width, count in [(short, 33, 12), (long, 135, 3)]:
            self.assertEqual(list(map(len, case.data.split(b'\n'))), [width] * count)
            self.assertEqual(case.stdout, b'0 %d 0 0 0 0\n' % count)

    def test_split_deltas_use_each_revision_and_skip_incomplete_inputs(self):
        def cell(before, after):
            return {'samples_ms': {'base': [before], 'candidate': [after]}, 'metric': 'guest_ms',
                    'median_ratio': 1, 'interval95': (1, 1), 'candidate_faster_rounds': 0, 'ratios': [1]}
        sizes = {'first-byte': cell(3, 5), 'last-byte': cell(7, 4), 'miss-33': cell(2, 3),
                 'miss-135': cell(1, 1)}
        engine = {**cell(1, 1), 'other_sizes': sizes}
        report = {'host': {'git_head': 'new'}, 'base_sha': 'old', 'complete': True,
                  'workloads': {'split-once': {'engines': {'direct-wasm': engine}}}}
        summary = trials.summary(report)
        self.assertIn('| direct-wasm | base | +4.000 | +5.000 | +1.000 |', summary)
        self.assertIn('| direct-wasm | candidate | -1.000 | +1.000 | +2.000 |', summary)
        del sizes['miss-135']
        self.assertNotIn('Split-once at equal input size', trials.summary(report))

    def test_scan_modules_are_distinct_for_both_engines_and_revisions(self):
        with tempfile.TemporaryDirectory() as work:
            output = Path(work) / 'out'
            dirs = {arm: Path(work) / arm for arm in trials.ARMS}
            for name in ('packets', *trials.CROSS_HOST):
                for engine in programs.WASM:
                    for arm, directory in dirs.items():
                        path = programs.artifact(directory, engine)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(f'{name}-{arm}-{engine}'.encode())
                    trials.save_scan_modules(name, engine, dirs, output)
            for name in ('packets', *trials.CROSS_HOST):
                for engine in programs.WASM:
                    for arm in trials.ARMS:
                        path = output / name / arm / f'{engine}.wasm'
                        self.assertEqual(path.read_bytes(), f'{name}-{arm}-{engine}'.encode())

    def test_word_count_keeps_standard_tail_and_paired_tail_distinct(self):
        fixtures = [programs.Case('invalid-tail', b'12345678\x7f', b'error\n', 1)]
        with patch.dict(programs.GENERATORS, {'word-count': lambda: fixtures}):
            cases = trials.trial_cases('word-count')
        self.assertEqual(cases['invalid-tail'].data, fixtures[0].data)
        self.assertEqual(cases['invalid-tail-15'].data, b'abcdefghijklmno\x7f')

    def test_repeated_and_changed_blocks_track_exact_diagnostics(self):
        repeated, changed, errors = trials.focused_cases('config-check', repeats=1)
        self.assertEqual(len(repeated.data), len(changed.data))
        self.assertEqual([i for i, (a, b) in enumerate(zip(repeated.data, changed.data)) if a != b],
                         list(range(17, 130, 16)))
        for case in (repeated, changed):
            self.assertEqual((case.status, case.stdout), (0, b''))
        self.assertEqual(errors.status, 1)
        self.assertEqual(len(errors.stdout.splitlines()), 100)
        self.assertEqual(errors.stdout.splitlines()[0], b'1:63: unknown field "u0"')
        with patch.dict(programs.GENERATORS, {'config-check': lambda: []}):
            cases = trials.trial_cases('config-check')
        control = cases['changed-control']
        for name, value in trials.HIGH_BLANKS.items():
            self.assertEqual(cases[name].data[10], value)
            self.assertEqual((cases[name].status, cases[name].stdout), (1, b'11:1: unexpected character\n'))
        self.assertEqual((control.status, control.stdout), (1, b'5:6: unexpected character\n'))

    def test_direct_digit_trials_cover_widths_and_adjacent_invalid_bytes(self):
        for name in ('sort', 'expressions', 'group-by'):
            with self.subTest(name=name), patch.dict(programs.GENERATORS, {name: lambda: []}):
                cases = trials.trial_cases(name)
                for key, byte in trials.INVALID_DIGITS.items():
                    self.assertIn(key, trials.EDGES[name])
                    self.assertIn(byte, cases[key].data)
                    self.assertEqual((cases[key].status, cases[key].stdout, cases[key].stderr), (1, b'error\n', b''))
        short, middle, padded = trials.focused_cases('sort', repeats=1)
        for case, widths in [(short, {1}), (middle, {4, 5, 6, 7}), (padded, {10})]:
            self.assertEqual(case.stdout, short.stdout)
            self.assertEqual(set(map(len, case.data.splitlines())), widths)
            self.assertEqual(list(map(int, case.data.splitlines())), [9, 0, 4, 9] * 4)
        digits, spaces, *_ = trials.focused_cases('expressions', repeats=2)
        self.assertEqual(len(digits.data), len(spaces.data))
        for case in (digits, spaces):
            values = [int(a) - int(b) for a, b in (line.split(b'-') for line in case.data.splitlines())]
            self.assertEqual(values, [9, 9])
            self.assertEqual(case.stdout, b'2 18\n')

    def test_strict_sort_failures_are_checked_on_all_three_builds(self):
        with patch.dict(programs.GENERATORS, {'sort': lambda: []}):
            cases = trials.trial_cases('sort')
        for key in trials.SORT_FAILURES:
            self.assertIn(key, trials.EDGES['sort'])
            self.assertEqual((cases[key].status, cases[key].stdout, cases[key].stderr), (1, b'error\n', b''))
            self.assertTrue(any(not row.isdigit() or len(row) > 10 for row in cases[key].data.splitlines()))
        case = cases['negative-zero']
        for engine in trials.engines('sort')['sort']:
            stdout = case.stdout
            if engine in programs.WASM:
                stdout = json.dumps({'stdout_base64': base64.b64encode(stdout).decode(), 'status': 0,
                                     'consumed_bytes': len(case.data)}).encode()
            reply = SimpleNamespace(returncode=0, stdout=stdout, stderr=b'')
            with patch.object(programs, 'run_case', return_value=reply), self.assertRaisesRegex(
                    ValueError, f'{engine}/negative-zero: expected'):
                programs.execute(Path('base'), engine, case, {'node': 'node'})

    def test_group_by_preserves_rows_and_totals_across_decimal_widths(self):
        _, short, padded = trials.focused_cases('group-by', repeats=1)
        for case, width in [(short, 1), (padded, 10)]:
            rows = [line.split(b',') for line in case.data.splitlines()]
            self.assertEqual({len(value) for _, value in rows}, {width})
            self.assertEqual([(key, int(value)) for key, value in rows],
                             [(b'a', 9), (b'bb', 0), (b'a', 4), (b'bb', 9)] * 4)
            self.assertEqual(case.stdout, b'rows 16 groups 2 total 88 top 52 squares 128\n')
        with patch.dict(programs.GENERATORS, {'group-by': lambda: []}):
            cases = trials.trial_cases('group-by')
        for key, byte in trials.INVALID_DIGITS.items():
            first, bad, last = cases[key].data.split(b'\n')[:3]
            self.assertEqual((first, bad, last), (b'b,0', b'a,000000009' + byte, b'b,1'))

    def test_expression_pairs_reach_both_i32_bounds_without_crossing_them(self):
        _, _, limits, interior = trials.focused_cases('expressions', repeats=2)
        self.assertEqual(len(limits.data), len(interior.data))
        for case, peak in [(limits, 2147483647), (interior, 1000000000)]:
            totals = []
            running = 0
            for line in case.data.splitlines():
                head, _, tail = line[1:].partition(b'-')
                running += int(line[:1] + head) - int(tail or b'0')
                totals.append(running)
            self.assertEqual(totals, [peak, 0, -peak - 1, -1, 0] * 2)
            self.assertEqual(case.stdout, b'10 0\n')
        with patch.dict(programs.GENERATORS, {'expressions': lambda: []}):
            cases = trials.trial_cases('expressions')
        for key in trials.I32_FAILURES:
            self.assertIn(key, trials.EDGES['expressions'])
            self.assertEqual((cases[key].status, cases[key].stdout, cases[key].stderr), (1, b'error\n', b''))

    def test_native_config_records_both_repeated_and_alternating_input_pairs(self):
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        fixtures = [programs.config_case(key, programs.CONFIG_GOOD)
                    for key in (*trials.EDGES['config-check'], 'large')]
        with patch.dict(programs.GENERATORS, {'config-check': lambda: fixtures}):
            cases = trials.trial_cases('config-check')
        focused = {case.name: case for case in trials.focused_cases('config-check', repeats=1)}
        with patch.object(programs, 'execute', return_value=({}, {'process_ms': 1})):
            result = trials.trial('config-check', 'unified-release', cases | focused, dirs, {}, list(focused))
        for key in ('repeat-block', 'changing-block'):
            self.assertEqual(set(result['checks'][key]), set(trials.ARMS))
            self.assertEqual(result['other_sizes'][key]['ratios'], [1.0] * 20)

    def test_equal_counts_and_bytes_control_for_different_key_widths(self):
        hot, control = trials.focused_cases('word-count', repeats=1)
        self.assertEqual(len(hot.data), len(control.data))
        self.assertEqual(hot.stdout, control.stdout)
        self.assertEqual(hot.stdout, b'words 32 distinct 8 max 4 squares 128\n')
        self.assertEqual(set(map(len, hot.data.split())), {8, 9, 15, 16})
        self.assertEqual(set(map(len, control.data.split())), {7, 17})
        group, *_ = trials.focused_cases('group-by', repeats=1)
        self.assertEqual(group.stdout, b'rows 20 groups 10 total 110 top 20 squares 40\n')
        log, = trials.focused_cases('log-summary', repeats=1)
        self.assertIn(b'malformed lines: 0', log.stdout)
        kv, *_ = trials.focused_cases('kv', repeats=1)
        self.assertEqual(kv.files, kv.final_files)
        self.assertEqual(kv.stdout, kv.data.replace(b'get ', b''))
        self.assertEqual(set(map(len, kv.stdout.splitlines())), {7, 8, 9, 15, 16, 17})

    def test_kv_matched_record_sizes_keep_tombstones_in_the_oracle(self):
        _, delete, overwrite = trials.focused_cases('kv', repeats=2)
        self.assertEqual(delete.files, overwrite.files)
        self.assertEqual(delete.stdout, overwrite.stdout)
        self.assertEqual(delete.data.count(b'delete '), 24)
        self.assertEqual(overwrite.data.count(b'set '), 48)
        self.assertEqual((delete.status, overwrite.status), (0, 0))
        initial = dict(delete.files)[programs.KV_STORE]
        deleted = dict(delete.final_files)[programs.KV_STORE]
        overwritten = dict(overwrite.final_files)[programs.KV_STORE]
        self.assertEqual(len(deleted), len(overwritten))
        self.assertNotEqual(deleted, overwritten)
        self.assertTrue(deleted.startswith(initial))
        for end in (deleted, overwritten):
            self.assertEqual(programs.kv_oracle._read_fixture(end), programs.kv_oracle._read_fixture(initial))

    def test_paired_kv_trials_reject_wrong_record_even_when_replay_matches(self):
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        _, case, overwrite = trials.focused_cases('kv', repeats=1)
        cases = dict.fromkeys((*trials.EDGES['kv'], 'large', case.name), case)
        valid = SimpleNamespace(returncode=0, stdout=case.stdout, stderr=b'', process_ms=1,
                                final_files=case.metadata()['expected_final_files'])
        stale = SimpleNamespace(returncode=0, stdout=case.stdout, stderr=b'', process_ms=1,
                                final_files=overwrite.metadata()['expected_final_files'])
        # Both validation arms and all standard sizes pass. The first
        # targeted invocation writes the wrong record with matching stdout.
        replies = [valid] * (len(cases) * 2 + len(programs.SIZES) * 40) + [stale]
        with patch.object(programs, 'run_case', side_effect=replies), self.assertRaisesRegex(ValueError, 'final files'):
            trials.trial('kv', 'unified-release', cases, dirs, {}, [case.name])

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

    def test_kv_native_and_wasm_reset_files_and_pair_mixed_batches(self):
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        # Tiny stand-ins exercise the real file staging, status, stdout and digest checks.
        fixtures = [programs.kv_case(name, {b'a': b'1'}, script) for name, script in {
            'small': b'get a\nset b 2\ndelete a\nget b\n',
            'medium': b'get a\ndelete a\nset a 3\nget a\n',
            'large': b'get a\nset b 2\ndelete a\nget b\nset c 3\n',
            'empty': b'',
            'no-final-newline': b'get a',
            'missing': b'get a\nget b\ndelete b\ndelete a\nget a\n',
            'bad-line': b'set b 1\nget b\nlist\nget b\n',
            'bad-key': b'get a\tb\n',
            'longest-value': b'get a\nset b 1\nget a\nget b\n',
        }.items()]
        with patch.dict(programs.GENERATORS, {'kv': lambda: fixtures}):
            cases = trials.trial_cases('kv')
        self.assertIn(b'line 3: a line is:', cases['bad-line'].stderr)
        self.assertEqual(cases['missing'].stderr.count(b'no such key'), 3)
        for engine in ('unified-release', *programs.WASM):
            order = []
            by_input = {case.data: case for case in cases.values()}

            def launch(args, *, cwd, input, **kwargs):
                case = by_input[input]
                binary = args[-4] if engine in programs.WASM else args[0]
                order.append((case.name, Path(binary).parent.parent.name))
                store = Path(cwd) / programs.KV_STORE
                self.assertEqual(input, case.data)
                self.assertEqual(store.read_bytes(), dict(case.files)[store.name])
                self.assertEqual(args[-2:], [store.name, 'batch'])
                store.write_bytes(dict(case.final_files)[store.name])
                if engine in programs.WASM:
                    self.assertEqual(args[-3], '--')
                    metrics = {'guest_ms': 2, 'status': case.status, 'consumed_bytes': len(input),
                               'stdout_base64': base64.b64encode(case.stdout).decode()}
                    return SimpleNamespace(returncode=0, stdout=json.dumps(metrics).encode(), stderr=case.stderr)
                return SimpleNamespace(returncode=case.status, stdout=case.stdout, stderr=case.stderr)

            with self.subTest(engine=engine), patch.object(programs.subprocess, 'run', side_effect=launch):
                cell = trials.trial('kv', engine, cases, dirs, {'node': 'node'})
                self.assertEqual(set(cell['checks']), set(cases))
                self.assertEqual(set(cell['other_sizes']), {'small', 'medium'})
                for size, data in [*cell['other_sizes'].items(), ('large', cell)]:
                    rounds = 10 if engine in programs.WASM else 20
                    self.assertEqual(data['orders'].count(trials.ARMS), rounds // 2)
                    self.assertEqual([arm for name, arm in order if name == size],
                                     [*trials.ARMS, *(arm for pair in data['orders'] for arm in pair)])
                    for arm in trials.ARMS:
                        self.assertEqual(cell['checks'][size][arm]['final_files'],
                                         cases[size].metadata()['expected_final_files'])

    def test_kv_refuses_missing_file_contract_and_timed_mutation(self):
        lost = programs.Case('small', b'', b'')
        with patch.dict(programs.GENERATORS, {'kv': lambda: [lost]}), self.assertRaisesRegex(ValueError, 'contract'):
            trials.trial_cases('kv')
        case = programs.kv_case('large', {}, b'set key value\n')
        cases = dict.fromkeys((*trials.EDGES['kv'], 'large'), case)
        dirs = {arm: Path(arm) for arm in trials.ARMS}
        valid = SimpleNamespace(returncode=0, stdout=b'', stderr=b'', process_ms=1,
                                final_files=case.metadata()['expected_final_files'])
        stale = SimpleNamespace(returncode=0, stdout=b'', stderr=b'', process_ms=1,
                                final_files=case.metadata()['files'])
        replies = [valid] * (len(cases) * 2 + 1) + [stale]
        with patch.object(programs, 'run_case', side_effect=replies), self.assertRaisesRegex(ValueError, 'final files'):
            trials.trial('kv', 'unified-release', cases, dirs, {})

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
            result = trials.native_reference('nbody', root, root / 'out', {'large': case}, tools)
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
                # Break the second timed invocation after both large warmups.
                if calls.count('large') == 4:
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
                patch.object(programs, 'system_info', return_value={'git_head': 'after', 'cpu': 'test'}), \
                patch.dict(programs.GENERATORS, {'config-check': lambda: [case]}), \
                patch.object(trials, 'focused_cases', return_value=[]), \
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
