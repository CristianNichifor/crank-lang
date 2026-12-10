import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bench_changed
import native_instruction_profile as profile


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


if __name__ == '__main__':
    unittest.main()
