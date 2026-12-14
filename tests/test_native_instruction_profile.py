from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.bench import bench_changed
from crank_lang.tooling import native_instruction_profile as profile


class ParseTests(unittest.TestCase):
    def test_counter_lines(self):
        text = 'instructions 120\nbranches 30\nbranch-misses unavailable No such file or directory\nminor-faults 7\n'
        self.assertEqual(profile.parse(text), {'instructions': 120, 'branches': 30, 'minor-faults': 7})

    def test_error_and_missing_instructions_are_unavailable(self):
        with self.assertRaisesRegex(profile.Unavailable, 'Permission denied'):
            profile.parse('error perf_event_open(instructions): Permission denied\n')
        with self.assertRaises(profile.Unavailable):
            profile.parse('branches 3\n')

    def test_perf_report(self):
        text = ('# Samples: 1K of event instructions:u\n#\n'
                '    61.50%  program  program  [.] uni_fn_main\n'
                '     2.25%  program  libc.so.6  [.] memcpy\n'
                '    30.00%  program  program  [.] uni_map_get\n')
        self.assertEqual(profile.parse_report(text, top=2), [(61.5, 'uni_fn_main'), (30.0, 'uni_map_get')])


class AttributionTests(unittest.TestCase):
    def test_sampler_lines(self):
        text = ('map 400000 2000 1000 /work/program\nmap 7f0000 1000 0 /usr/lib/libc.so.6\n'
                'ip 401010\nip 7f0200\nlost 2\nthrottled 1\n')
        maps, ips, lost, throttled = profile.parse_samples(text)
        self.assertEqual(maps, [(0x400000, 0x2000, 0x1000, '/work/program'), (0x7f0000, 0x1000, 0, '/usr/lib/libc.so.6')])
        self.assertEqual((ips, lost, throttled), ([0x401010, 0x7f0200], 2, 1))
        with self.assertRaisesRegex(profile.Unavailable, 'denied'):
            profile.parse_samples('error perf_event_open: Permission denied\n')

    def test_nm_symbols_keep_sizes_and_drop_versions(self):
        text = ('0000000000001100 0000000000000040 T build\n0000000000001140 t check\n'
                '0000000000002000 0000000000000010 D data\n0000000000003000 0000000000000020 T malloc@@GLIBC_2.2.5\n')
        self.assertEqual(profile.parse_nm(text), [(0x1100, 0x40, 'build'), (0x1140, 0, 'check'),
                                                  (0x3000, 0x20, 'malloc')])

    def test_attribute_maps_file_offsets_to_symbols(self):
        maps = [(0x555000, 0x2000, 0x1000, '/work/program'), (0x7f0000, 0x1000, 0, '/usr/lib/libc.so.6')]
        symbols = {'/work/program': [(0x1100, 0x40, 'u_function_0'), (0x1200, 0x10, 'u_function_1')],
                   '/usr/lib/libc.so.6': [(0x100, 0x20, 'malloc')]}
        segments = {'/work/program': [(0x1000, 0x1000, 0x2000)], '/usr/lib/libc.so.6': [(0, 0, 0x1000)]}
        ips = [0x555100, 0x555120, 0x555200, 0x7f0110, 0x7f0500, 0x900000]
        counts = profile.attribute(maps, ips, symbols.get, segments.get)
        self.assertEqual(dict(counts), {'u_function_0': 2, 'u_function_1': 1, 'malloc@libc.so.6': 1,
                                        '[libc.so.6]': 1, '[unknown]': 1})

    def test_crank_symbols_follow_function_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'module.ir.json'
            path.write_text('{"functions": [], "c_symbols": {"build": "u_function_build_0", "check": "uni_check"}}')
            names = profile.crank_symbols(path)
        self.assertEqual(names, {'u_function_build_0': 'build', 'uni_check': 'check'})

    def test_binary_trees_mapping(self):
        rename = {'u_function_0': 'bottom_up', 'u_function_1': 'check', 'u_function_2': 'run'}
        native = ({'u_function_0': 0.5, 'u_function_1': 0.3, 'u_function_2': 0.1, 'malloc@libc.so.6': 0.1}, 1000, 2000)
        c_port = ({'build': 0.6, 'check': 0.3, 'main': 0.05, '[libc.so.6]': 0.05}, 1000, 1000)
        rows = {row[0]: row for row in profile.gap_rows('binary-trees', native, c_port, rename)}
        self.assertEqual(list(rows), ['build', 'check', 'other program code', 'libraries'])
        self.assertEqual(rows['build'][1:4], (1000, 600, 1.667))
        self.assertEqual(rows['check'][1:4], (600, 300, 2.0))
        self.assertEqual(rows['other program code'][1:3], (200, 50))
        self.assertAlmostEqual(rows['build'][4], (0.5 * 0.5 / 1000) ** 0.5)

    def test_gap_rows_are_not_gated(self):
        item = {'suite': 'programs', 'key': 'nbody medium gap program native estimate', 'base': 1, 'candidate': 100}
        self.assertEqual(bench_changed.count_regressions([item], 1), [])

    def test_default_mapping_compares_the_whole_program(self):
        rows = profile.gap_rows('nbody', ({'advance': 1.0}, 10, 100), ({'main': 1.0}, 10, 80))
        self.assertEqual(rows, [('program', 100, 80, 1.25, 0.0)])


class GateTests(unittest.TestCase):
    def test_unavailable_counts_skip_with_a_reason(self):
        out = io.StringIO()
        with mock.patch.object(bench_changed, 'native_availability', return_value=(False, 'paranoid 3')), \
                contextlib.redirect_stdout(out), tempfile.TemporaryDirectory() as tmp:
            static = bench_changed.probe_native_programs(bench_changed.ROOT, Path(tmp))
        self.assertEqual(static, {'native counts': 'unavailable: paranoid 3'})
        self.assertIn('native counts unavailable: paranoid 3', out.getvalue())
        evidence = [{'suite': 'programs', 'key': 'native counts', 'base': static['native counts'],
                     'candidate': static['native counts'], 'same': True}]
        self.assertEqual(bench_changed.count_regressions(evidence, 1), [])

    def test_a_gated_run_without_native_counts_fails_unless_told(self):
        def run(*options, counted):
            evidence = [{'suite': 'programs', 'key': 'nbody medium native executed total', 'same': True,
                         'base': 100 if counted else None, 'candidate': 100}]
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(bench_changed, 'ROOT', Path(tmp)), \
                    mock.patch.object(bench_changed, 'CACHE', Path(tmp)), \
                    mock.patch.object(bench_changed, 'resolve', lambda ref: 'c' * 40), \
                    mock.patch.object(bench_changed, 'changed_files', lambda *args: []), \
                    mock.patch.object(bench_changed, 'export', lambda commit: Path(tmp)), \
                    mock.patch.object(bench_changed, 'tool_identity', dict), \
                    mock.patch.object(bench_changed, 'run_suite', lambda *args: ([], evidence)), \
                    mock.patch.object(bench_changed, 'native_availability', lambda: available), \
                    contextlib.redirect_stdout(io.StringIO()):
                return bench_changed.main(['--base', 'a', '--candidate', 'b', '--suites', 'programs', *options])

        available = (True, '')
        gate = ('--max-count-increase', '1')
        self.assertEqual(run(*gate, counted=True), 0)
        self.assertEqual(run(*gate, counted=False), 1)   # a base that was cached without them
        self.assertEqual(run(counted=False), 0)
        available = (False, 'paranoid 4')
        with self.assertRaisesRegex(SystemExit, 'paranoid 4'):
            run(*gate, counted=False)
        self.assertEqual(run(*gate, '--no-native-counts', counted=False), 0)

    def test_tools_built_at_the_same_time_stay_executable(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(profile, 'CACHE', Path(tmp)):
            with ThreadPoolExecutor(8) as pool:
                built = set(pool.map(lambda _: profile.helper(), range(8)))
            binary, = built
            self.assertEqual([path.name for path in Path(tmp).iterdir()], [binary.name])
            self.assertTrue(os.access(binary, os.X_OK))
            binary.chmod(0o644)   # a copy an older build left half finished
            self.assertTrue(os.access(profile.helper(), os.X_OK))

    def test_native_total_is_gated_and_c_port_is_not(self):
        evidence = [
            {'suite': 'programs', 'key': 'nbody medium native executed total', 'base': 100, 'candidate': 103, 'same': False},
            {'suite': 'programs', 'key': 'nbody medium c-port instructions', 'base': 100, 'candidate': 150, 'same': False},
            {'suite': 'programs', 'key': 'nbody medium native/c-port instructions', 'base': 1.0, 'candidate': 2.0, 'same': False},
            {'suite': 'programs', 'key': 'nbody medium native branch-misses', 'base': 10, 'candidate': 90, 'same': False},
        ]
        found = bench_changed.count_regressions(evidence, 1)
        self.assertEqual([item['key'] for item in found], ['nbody medium native executed total'])


@unittest.skipUnless(profile.available()[0], f'native counts unavailable: {profile.available()[1]}')
class SmokeTests(unittest.TestCase):
    def test_counts_a_real_run(self):
        result = profile.count(sys.executable, b'hi', ('-c', 'import sys; sys.stdout.write(sys.stdin.read())'))
        self.assertEqual((result['status'], result['stdout']), (0, b'hi'))
        self.assertGreater(result['instructions'], 1000)

    def test_the_input_is_a_file(self):
        # One read returns all of a file, but only what its writer has written so far of a pipe.
        data = b'x' * (1 << 20)
        result = profile.count(sys.executable, data, ('-c', 'import os; print(len(os.read(0, 1 << 20)))'))
        self.assertEqual((result['status'], result['stdout']), (0, b'1048576\n'))


if __name__ == '__main__':
    unittest.main()
