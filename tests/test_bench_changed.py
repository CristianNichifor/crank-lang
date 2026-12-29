import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.bench import bench_changed


class SelectionTests(unittest.TestCase):
    def test_paths_select_covering_suites(self):
        cases = {
            ('crank_lang/incremental/semantic_session.py',): {'compile', 'edit-reuse'},
            ('tools/bench/edit_support.py',): {'compile', 'edit-reuse'},
            ('crank_lang/backends/direct_wasm/direct_wasm_memory.py',): {'compile', 'direct-wasm', 'config-arena', 'programs'},
            ('core/map.crk',): {'compile', 'direct-wasm', 'clang-wasm', 'config-arena', 'programs'},
            ('crank_lang/backends/shared/backend_ops.py',): {'compile', 'clang-wasm', 'config-arena', 'programs'},
            ('examples/word-count.crk',): {'programs'},
            ('examples/utf8-echo.crk',): {'direct-wasm', 'clang-wasm', 'programs'},
            ('benchmarks/programs/nbody/main.crk',): {'programs'},
            ('applications/log_summary/entry.crk',): {'programs'},
            ('applications/config_check/syntax.crk',): {'programs'},
            ('crank_lang/frontend/frontend.py',): {'compile', 'edit-reuse', 'direct-wasm', 'clang-wasm'},
            ('docs/guides/ci.md', 'tests/test_map.py'): set(),
        }
        for changed, expected in cases.items():
            with self.subTest(changed=changed):
                self.assertEqual(set(bench_changed.select(list(changed))), expected)

    def test_explicit_suites_override_selection_and_are_checked(self):
        self.assertEqual(bench_changed.select(['docs/guides/ci.md'], ['edit-reuse']), ['edit-reuse'])
        with self.assertRaises(ValueError):
            bench_changed.select([], ['nope'])

    def test_render_marks_differing_evidence(self):
        text = bench_changed.render(
            [{'suite': 'compile', 'metric': 'm', 'base': 2.0, 'candidate': 1.0, 'ratio': 0.5, 'pairs': 3}],
            [{'suite': 'compile', 'key': 'k', 'base': 'a', 'candidate': 'b', 'same': False}])
        self.assertIn('0.500', text)
        self.assertIn('NO', text)


class MainWorkloadTests(unittest.TestCase):
    def test_a_tree_without_the_source_skips_the_workload(self):
        with tempfile.TemporaryDirectory() as directory:
            tree, work = Path(directory) / 'tree', Path(directory) / 'work'
            tree.mkdir(), work.mkdir()
            found = bench_changed._main_instructions(tree, work, 'direct',
                                                     (('missing', 'examples/missing.crk', b'input', b'output'),))
        self.assertEqual(found, {})

    def test_replacement_paths_select_both_wasm_suites(self):
        for name in ('regex-replace', 'regex-replace-limit'):
            path = f'benchmarks/{name}/main.crk'
            self.assertEqual(bench_changed.select([path]), ['direct-wasm', 'clang-wasm'])

    def test_worker_programs_select_both_wasm_suites(self):
        for path in ('tools/checks/wasm_thread_probe/spawn_batch.crk',
                     'tools/checks/wasm_thread_probe/spawn_float.crk',
                     'tests/fixtures/work-team.crk'):
            with self.subTest(path=path):
                self.assertEqual(bench_changed.select([path]), ['direct-wasm', 'clang-wasm'])

    def test_channel_and_dispatch_paths_select_both_wasm_suites(self):
        for path in ('sync-channel-tasks', 'sync-channel-records', 'sync-channel-blocks', 'sync-channel-multi',
                     'sync-channel-shared', 'sync-channel-shared-records', 'sync-channel-shared-blocks',
                     'sync-channel-multi-records', 'sync-channel-multi-blocks',
                     'dyn-choice', 'dyn-exclusive-field', 'dyn-loan', 'dyn-multiple', 'dyn-owner',
                     'dyn-projection', 'dyn-rebind', 'dyn-slice', 'dyn-upcast',
                     'dyn-field', 'dyn-return', 'dyn-mutable', 'dyn-fallible', 'dyn-record-result', 'dyn-nested-record', 'dyn-nested-result',
                     'owning-box', 'arena-transfer', 'error-trace', 'generic-data-bounds',
                     'traits-derived-generic-equal', 'traits-derived-generic-enum', 'support/derived_generic_enum',
                     'traits-derived-describe', 'traits-derived-generic-order', 'support/derived_generic_order'):
            with self.subTest(path=path):
                self.assertEqual(bench_changed.select([f'tests/pass/{path}.crk']), ['direct-wasm', 'clang-wasm'])

    def test_main_checks_full_output_exit_and_consumption_before_counting(self):
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory)
            (tree / 'main.crk').touch()
            (tree / 'wasm-runtime.mjs').touch()
            built = tree / 'main-example-direct'
            built.mkdir()
            (built / 'module.wasm').touch()
            profiler = tree / 'profiler.py'
            profiler.write_text("""def run_main(binary, data, runtime):
    return dict(status=1 if data == b'exit' else 0, stdout=b'a' * 25, consumed=4)
""")
            with mock.patch.object(bench_changed, 'PROFILER', profiler):
                for data, expected in ((b'exit', b'a' * 25), (b'partial', b'a' * 25), (b'full', b'a' * 24 + b'b')):
                    with self.subTest(data=data), self.assertRaisesRegex(RuntimeError, 'unexpected main result'):
                        bench_changed._main_instructions(tree, tree, 'direct',
                                                         (('example', 'main.crk', data, expected),))

    def test_counts_use_the_gated_cost_keys(self):
        namespace = {'BYTES_PER_INSTRUCTION': bench_changed.BYTES_PER_INSTRUCTION}
        exec(bench_changed.MAIN_COUNTS, namespace)

        class Profile:
            @staticmethod
            def whole_run(run):
                return run['rows']

            @staticmethod
            def totals(rows):
                return rows

        rows = {'total': 10, 'op_weight': 2, 'copy_bytes': 8, 'fill_bytes': 8}
        found = namespace['main_counts'](Profile, 'startup direct', {'rows': rows, 'status': 0, 'stdout': b'ok\n'})
        self.assertEqual(found['startup direct executed cost'], 14.0)
        self.assertEqual(found['startup direct result'], '0 ok')
        self.assertEqual(found['startup direct executed total'], 10)


class EditReuseTests(unittest.TestCase):
    def test_edit_probe_selects_the_strict_launcher_per_tree_and_keeps_session_metrics(self):
        for layout, launcher in (('flat', 'semantic_session.py'),
                                 ('packaged', 'semantic_session.py'),
                                 ('packaged', 'compiler_bootstrap.py')):
            with self.subTest(layout=layout, launcher=launcher), tempfile.TemporaryDirectory() as directory:
                tree = Path(directory)
                scripts = tree / 'crank_lang/incremental' if layout == 'packaged' else tree
                worker = tree / 'tools/bench' if layout == 'packaged' else tree
                for folder in (scripts, worker): folder.mkdir(parents=True, exist_ok=True)
                (scripts / 'semantic_session.py').touch()
                (scripts / launcher).touch()
                client = worker / 'benchmark_semantic_session.py'
                client.touch()
                work = tree / 'work'
                work.mkdir()

                def fake_run(command, cwd):
                    self.assertEqual(cwd, tree)
                    self.assertEqual(command[:-2], [sys.executable, '-I', '-S', scripts / launcher, client, '_worker'])
                    request, response = command[-2:]
                    self.assertEqual(json.loads(request.read_text())['arm'], 'session')
                    response.write_text(json.dumps({'samples': [{
                        'scenario': 'unchanged', 'duration_ns': 2000000, 'ir_sha256': 'abc',
                        'cache_after': {'hits': 1, 'misses': 2}}]}))

                with mock.patch.object(bench_changed, '_run', fake_run):
                    timed, evidence = bench_changed.probe_edit_reuse(tree, work)
                self.assertEqual(timed, {'session unchanged ms': 2.0})
                self.assertEqual(evidence, {'unchanged IR': 'abc', 'unchanged cache hits/misses': '1/2'})

    def test_both_arms_compile_the_same_workload_path(self):
        seen = []

        def fake_run(command, cwd, env=None, timeout=900):
            request, response = Path(command[-2]), Path(command[-1])
            seen.append(json.loads(request.read_text())['work_dir'])
            response.write_text(json.dumps({'samples': []}))

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(bench_changed, '_run', fake_run):
            for arm in ('base', 'candidate'):
                work = Path(directory) / 'edit-reuse' / arm
                work.mkdir(parents=True)
                bench_changed.probe_edit_reuse(Path(directory), work)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])


class ConfigCountTests(unittest.TestCase):
    def test_structural_counts_become_evidence(self):
        counts = {'baseline': {'input': 'small', 'summary': {'key_hashes': 10, 'entries': 4}},
                  'candidate': {'input': 'small', 'summary': {'key_hashes': 8, 'entries': 4}}}
        evidence = {item['key']: item for item in bench_changed.config_counts_evidence(counts)}
        self.assertEqual(evidence['small key_hashes']['base'], 10)
        self.assertFalse(evidence['small key_hashes']['same'])
        self.assertTrue(evidence['small entries']['same'])
        self.assertEqual(bench_changed.config_counts_evidence({}), [])


class ProgramsSuiteTests(unittest.TestCase):
    def test_untimed_suite_probes_each_arm_once_and_gates_totals(self):
        calls = []

        def probe(tree, work):
            calls.append(tree)
            total = 100 if tree == 'base' else 120
            return {}, {'nbody small direct executed total': total, 'nbody small direct result': '0 x'}

        suite = bench_changed.Suite(('x',), probe, 'test', timed=False)
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(bench_changed.SUITES, {'programs-test': suite}), \
                mock.patch.object(bench_changed, 'CACHE', Path(directory)):
            rows, evidence = bench_changed.run_suite('programs-test', 'base', 'candidate', 'c' * 40, 3, False,
                                                     Path(directory) / 'work', {})
        self.assertEqual(calls, ['base', 'candidate'])
        self.assertEqual(rows, [])
        self.assertEqual(len(bench_changed.count_regressions(evidence, 1)), 1)
        self.assertTrue(all(item['same'] for item in evidence if item['key'].endswith(' result')))


class CountGateTests(unittest.TestCase):
    def evidence(self, base, cand, key='direct executed total'):
        return [{'suite': 'direct-wasm', 'key': key, 'base': base, 'candidate': cand, 'same': base == cand}]

    def test_result_in_workload_name_does_not_turn_counts_into_output(self):
        for name in ('dyn-record-result', 'dyn-nested-result'):
            with self.subTest(name=name):
                key = f'{name} direct'
                counts = self.evidence(966, 950, key + ' executed total')
                counts += self.evidence(1085, 1069, key + ' executed cost')
                self.assertFalse(bench_changed.results_differ(counts + self.evidence('ok', 'ok', key + ' result')))
                self.assertTrue(bench_changed.results_differ(counts + self.evidence('ok', 'bad', key + ' result')))
                self.assertFalse(bench_changed.results_differ(self.evidence(None, 'ok', key + ' result')))
                rise = self.evidence(100, 102, key + ' executed cost')
                self.assertEqual(bench_changed.count_regressions(rise, 1), rise)

    def test_only_executed_counts_past_the_limit_regress(self):
        self.assertEqual(len(bench_changed.count_regressions(self.evidence(1000, 1011), 1)), 1)
        self.assertEqual(bench_changed.count_regressions(self.evidence(1000, 1010), 1), [])
        self.assertEqual(bench_changed.count_regressions(self.evidence(1000, 900), 1), [])
        self.assertEqual(bench_changed.count_regressions(self.evidence('a', 'b', 'direct module.wasm'), 1), [])
        self.assertEqual(bench_changed.count_regressions(self.evidence(1000, 2000), None), [])
        self.assertEqual(bench_changed.count_regressions(self.evidence(40, 52, 'direct executed store'), 1), [])

    def test_cost_is_gated_instead_of_the_raw_total(self):
        # Inline stores replacing bulk copies: more instructions, far fewer bytes moved.
        total = self.evidence(1000, 1060, 'nbody small direct executed total')
        cheaper = total + self.evidence(1500, 1200, 'nbody small direct executed cost')
        self.assertEqual(bench_changed.count_regressions(cheaper, 1), [])
        dearer = total + self.evidence(1500, 1600, 'nbody small direct executed cost')
        self.assertEqual([item['key'] for item in bench_changed.count_regressions(dearer, 1)],
                         ['nbody small direct executed cost'])

    def test_raw_total_is_gated_when_an_arm_has_no_cost(self):
        evidence = self.evidence(1000, 1060) + self.evidence(None, 1200, 'direct executed cost')
        self.assertEqual([item['key'] for item in bench_changed.count_regressions(evidence, 1)],
                         ['direct executed total'])

    def test_an_accepted_row_raises_only_its_own_limit(self):
        evidence = (self.evidence(1000, 1020, 'word-count small direct executed cost')
                    + self.evidence(1000, 1020, 'word-count small clang executed cost'))
        allowances = {('direct-wasm', 'word-count small direct'): 1.5}
        self.assertEqual([item['key'] for item in bench_changed.count_regressions(evidence, 1, allowances)],
                         ['word-count small clang executed cost'])
        allowances = {('direct-wasm', 'word-count small direct'): 0.5}
        self.assertEqual(len(bench_changed.count_regressions(evidence, 1, allowances)), 2)

    def test_only_lines_added_to_the_count_accepted_file_count(self):
        old = '1% [programs nbody small direct] earlier rise\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / bench_changed.COUNT_ACCEPTED
            path.parent.mkdir(parents=True)
            with mock.patch.object(bench_changed, '_git', lambda *args: old):
                path.write_text(old)
                self.assertEqual(bench_changed.accepted_counts('base', directory), ({}, []))
                line = '1.4% [programs word-count small direct] a reason'
                path.write_text('# comment\n' + old + line + '\n')
                self.assertEqual(bench_changed.accepted_counts('base', directory),
                                 ({('programs', 'word-count small direct'): 1.4}, [line]))
                for bad in ('1% reason\n', '1% [programs] reason\n', '1% [programs nbody small]\n',
                            '0% [programs nbody small] reason\n', 'x% [programs nbody small] reason\n',
                            '1% [program nbody small] reason\n'):
                    path.write_text(old + bad)
                    with self.assertRaises(SystemExit):
                        bench_changed.accepted_counts('base', directory)

    def test_cost_charges_one_instruction_per_eight_bytes(self):
        self.assertEqual(bench_changed.executed_cost(100, 0, 64, 16), 110)
        self.assertIsNone(bench_changed.executed_cost(100, 0, 64, None))

    def test_cost_adds_the_weight_of_dear_instructions(self):
        self.assertEqual(bench_changed.executed_cost(100, 19, 0, 0), 119)
        self.assertIsNone(bench_changed.executed_cost(100, None, 0, 0))

    def test_markdown_marks_the_regression(self):
        evidence = self.evidence(1000, 1100)
        report = {'base': 'a' * 40, 'candidate': 'b' * 40, 'suites': ['direct-wasm'], 'samples': 5,
                  'loadavg_before': (1.0, 1.0, 1.0), 'loadavg_after': (1.0, 1.0, 1.0), 'evidence': evidence,
                  'rows': [{'suite': 'direct-wasm', 'metric': 'direct borrowing guest ms', 'base': 2.0,
                            'candidate': 1.0, 'ratio': 0.5, 'pairs': 5}]}
        text = bench_changed.render_markdown(report, bench_changed.count_regressions(evidence, 1))
        self.assertIn('REGRESSED', text)
        self.assertIn('executed cost', text)
        self.assertIn('0.500', text)


class CompilerThroughputTests(unittest.TestCase):
    def test_suite_is_selected_only_on_request(self):
        self.assertNotIn('compiler-throughput', bench_changed.select(['crank_lang/frontend/frontend.py', 'crank_lang/backends/c/backend.py', 'core/map.crk']))
        self.assertEqual(bench_changed.select(['docs/guides/ci.md'], ['compiler-throughput']), ['compiler-throughput'])

    def test_rise_past_the_limit_fails_unless_the_change_accepts_it(self):
        key = 'application emit-c compiler instructions/line'
        evidence = [{'suite': 'compiler-throughput', 'key': key, 'base': 1000.0, 'candidate': 1030.0, 'same': False},
                    {'suite': 'compiler-throughput', 'key': 'application source lines', 'base': 5, 'candidate': 9,
                     'same': False}]
        self.assertEqual(bench_changed.compiler_regressions(evidence, 2.0), evidence[:1])
        self.assertEqual(bench_changed.compiler_regressions(evidence, 2.0, [(frozenset(), 1.0)]), [])
        self.assertEqual(bench_changed.compiler_regressions(evidence, None), [])
        evidence[0]['candidate'] = 900.0
        self.assertEqual(bench_changed.compiler_regressions(evidence, 0.0), [])

    def test_a_slower_build_behind_more_library_fails_by_its_total(self):
        def row(key, base, candidate):
            return {'suite': 'compiler-throughput', 'key': key, 'base': base, 'candidate': candidate, 'same': False}

        evidence = [row('imports source lines', 100, 126), row('imports check compiler instructions', 1000, 1126),
                    row('imports check compiler instructions/line', 10.0, 8.9),
                    row('small check compiler instructions', 1000, 1050)]
        regressions = bench_changed.compiler_regressions
        self.assertEqual(regressions(evidence, 2.0), [])
        self.assertEqual(regressions(evidence, 2.0, (), 5.0), [evidence[1]])
        self.assertEqual(regressions(evidence, None, (), 5.0), [])
        for scope, found in ((('imports', 'check', 'total'), []), (('imports', 'total'), []), ((), []),
                             (('imports', 'check', 'per-line'), [evidence[1]]), (('small', 'total'), [evidence[1]]),
                             (('imports', 'emit-c', 'total'), [evidence[1]])):
            with self.subTest(scope=scope):
                self.assertEqual(regressions(evidence, 2.0, [(frozenset(scope), 8.0)], 5.0), found)

    def test_only_lines_added_to_the_accepted_file_count(self):
        old = '2% first feature\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / bench_changed.ACCEPTED
            path.parent.mkdir(parents=True)
            with mock.patch.object(bench_changed, '_git', lambda *args: old):
                path.write_text(old)
                self.assertEqual(bench_changed.accepted_increase('base', directory), ([], []))
                path.write_text('# comment\n' + old + '1.5% option(T) matching\n2% first feature\n')
                self.assertEqual(bench_changed.accepted_increase('base', directory),
                                 ([(frozenset(), 1.5), (frozenset(), 2.0)],
                                  ['1.5% option(T) matching', '2% first feature']))
                line = '7% [imports check total] a module moved'
                path.write_text(old + line + '\n')
                self.assertEqual(bench_changed.accepted_increase('base', directory),
                                 ([(frozenset({'imports', 'check', 'total'}), 7.0)], [line]))
                for bad in ('3%\n', 'x% reason\n', '-1% reason\n', 'no percent\n',
                            '3% [imports total]\n', '3% [] reason\n', '3% [import total] reason\n'):
                    path.write_text(old + bad)
                    with self.assertRaises(SystemExit):
                        bench_changed.accepted_increase('base', directory)

    def test_missing_accepted_file_in_the_base_accepts_every_line(self):
        def no_file(*args):
            raise bench_changed.subprocess.CalledProcessError(128, 'git')

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / bench_changed.ACCEPTED
            path.parent.mkdir(parents=True)
            path.write_text('1% a reason\n')
            with mock.patch.object(bench_changed, '_git', no_file):
                self.assertEqual(bench_changed.accepted_increase('base', directory), ([(frozenset(), 1.0)], ['1% a reason']))

    def test_probe_counts_each_mode_per_source_line(self):
        def run(count, tree, work, mode, source):
            return 1000 if count else '4'

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(bench_changed, '_throughput_run', run):
            tree = Path(directory) / 'tree'
            tree.mkdir()
            (tree / 'one.crk').write_text('x')
            with mock.patch.object(bench_changed, 'CACHE', Path(directory) / 'cache'):
                _, found = bench_changed.probe_compiler_throughput(
                    tree, tree, (('one', 'one.crk'), ('gone', 'gone.crk')), ('check', 'emit-c'),
                    counter=('test counter', lambda argv, cwd: 0))
        self.assertEqual(found, {'compiler counter': 'test counter', 'one source lines': 4,
                                 'one check compiler instructions': 1000,
                                 'one check compiler instructions/line': 250.0,
                                 'one emit-c compiler instructions': 1000,
                                 'one emit-c compiler instructions/line': 250.0})

    RECORDED_VALGRIND_LOG = (
        "==4242== Cachegrind, a high-precision tracing profiler\n"
        "==4242== Using Valgrind-3.22.0 and LibVEX; rerun with -h for copyright info\n"
        "==4242== Command: /usr/bin/python3 crank.py check examples/numeric.crk\n"
        "==4242== \n"
        "==4242== \n"
        "==4242== I   refs:      1,839,552,914\n")

    def test_valgrind_log_is_parsed_and_a_log_without_the_count_is_refused(self):
        self.assertEqual(bench_changed.parse_cachegrind(self.RECORDED_VALGRIND_LOG), 1839552914)
        with self.assertRaises(RuntimeError):
            bench_changed.parse_cachegrind('==1== Command: python\n')

    def test_valgrind_is_run_without_cache_simulation(self):
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(argv)
            log = next(part for part in argv if part.startswith('--log-file=')).split('=', 1)[1]
            Path(log).write_text(self.RECORDED_VALGRIND_LOG)
            return mock.Mock(returncode=0, stderr=b'')

        with mock.patch.object(bench_changed.subprocess, 'run', fake_run), \
                mock.patch.object(bench_changed, '_fixed_layout', lambda: ['setarch', 'x86_64', '-R']):
            self.assertEqual(bench_changed._count_valgrind(['python', 'x.py'], '.'), 1839552914)
        self.assertEqual(seen[0][:6], ['setarch', 'x86_64', '-R', 'valgrind', '--tool=cachegrind', '--cache-sim=no'])
        self.assertEqual(seen[0][-2:], ['python', 'x.py'])

    # Like Valgrind without --trace-children=yes, it loses a command that execs another.
    FAKE_VALGRIND = """#!{python}
import os, subprocess, sys
command = [part for part in sys.argv[1:] if not part.startswith('--')]
log = next(part for part in sys.argv if part.startswith('--log-file=')).split('=', 1)[1]
status = subprocess.run(command).returncode
with open(log, 'w') as out:
    print('==1== Command:', *command, file=out)
    if 'python' in os.path.basename(command[0]):
        print('==1== I   refs:      1,234', file=out)
sys.exit(status)
"""

    def fallback_count(self, run=lambda count: count([sys.executable, '-c', 'pass'], None)):
        with mock.patch.dict(bench_changed._COUNTER, clear=True), \
                mock.patch.object(bench_changed, 'native_availability', lambda: (False, 'denied')):
            name, count = bench_changed.choose_counter('auto')
            self.assertTrue(name.startswith('valgrind'))
            return run(count)

    def test_fallback_hands_valgrind_the_compiler_and_not_a_wrapper(self):
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / 'valgrind'
            stub.write_text(self.FAKE_VALGRIND.format(python=sys.executable))
            stub.chmod(0o755)
            with mock.patch.dict(os.environ, {'PATH': directory + os.pathsep + os.environ['PATH']}):
                self.assertEqual(self.fallback_count(lambda count: bench_changed._throughput_run(
                    count, bench_changed.ROOT, Path(directory), 'check', 'examples/numeric.crk')), 1234)

    @unittest.skipUnless(shutil.which('valgrind'), 'valgrind is not installed')
    def test_fallback_counts_a_trivial_command_with_the_real_valgrind(self):
        self.assertGreater(self.fallback_count(), 1_000_000)

    def test_counted_modes_start_no_process(self):
        # Valgrind would miss it, and perf_event_open would count it.
        watch = ("import runpy, sys\n"
                 "def hook(event, args):\n"
                 "    if event.startswith(('subprocess.', 'os.exec', 'os.fork', 'os.posix_spawn', 'os.spawn', 'os.system')):\n"
                 "        sys.stderr.write('STARTED ' + event)\n"
                 "sys.addaudithook(hook)\n"
                 "sys.argv = sys.argv[1:]\n"
                 "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        root, source = bench_changed.ROOT, dict(bench_changed.THROUGHPUT_SOURCES)['imports']
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory) / 'helper.py'
            helper.write_text(bench_changed.for_tree(bench_changed.THROUGHPUT_HELPER, root))
            for mode in bench_changed.THROUGHPUT_MODES:
                command = [root / 'crank', 'check', source] if mode == 'check' else [helper, root, mode, source, directory]
                with self.subTest(mode=mode):
                    run = subprocess.run([sys.executable, '-c', watch, *map(str, command)], cwd=root,
                                         capture_output=True, text=True, timeout=120)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertNotIn('STARTED', run.stderr)

    def test_counter_is_perf_then_valgrind_and_no_counter_fails(self):
        def choose(perf, valgrind):
            with mock.patch.dict(bench_changed._COUNTER, clear=True), \
                    mock.patch.object(bench_changed, 'native_availability', lambda: perf[:2]), \
                    mock.patch.object(bench_changed, '_count_perf', lambda argv, cwd: perf[2]), \
                    mock.patch.object(bench_changed.shutil, 'which', lambda name: valgrind):
                return bench_changed.choose_counter('auto')[0]

        self.assertEqual(choose((True, '', 5), None), 'perf_event_open')
        self.assertTrue(choose((False, 'denied', 0), '/usr/bin/valgrind').startswith('valgrind'))
        self.assertTrue(choose((True, '', 0), '/usr/bin/valgrind').startswith('valgrind'))   # a PMU that reads zero
        for perf in ((False, 'denied', 0), (True, '', 0)):
            with self.assertRaises(SystemExit) as caught:
                choose(perf, None)
            self.assertIn('no instruction counter works', str(caught.exception))

    def test_valgrind_counts_only_the_imports_source(self):
        labels = [label for label, _ in bench_changed.THROUGHPUT_SOURCES if label in bench_changed.VALGRIND_LABELS]
        self.assertEqual(labels, ['imports'])


if __name__ == '__main__':
    unittest.main()
