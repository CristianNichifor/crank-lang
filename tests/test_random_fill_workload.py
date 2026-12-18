"""The random-fill count workload must run through the production host adapter."""
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from tools.bench import bench_changed, benchmark_programs as programs


class RandomFillWorkloadTests(unittest.TestCase):
    def test_count_workload_has_bounded_byte_oracles(self):
        workload = 'random-fill'
        self.assertIn(workload, bench_changed.PROGRAM_WORKLOADS)
        self.assertTrue(programs.source_path(workload).is_file())
        cases = {case.name: case for case in programs.GENERATORS[workload]()}
        self.assertEqual(cases['small'].stdout, b'65536\n')
        self.assertEqual(cases['medium'].stdout, b'1048576\n')
        self.assertEqual(cases['large'].stdout, b'8388608\n')
        self.assertEqual(cases['zero'].stdout, b'0\n')
        self.assertEqual(cases['too-large'].data, b'2049')
        self.assertEqual(cases['too-large'].status, 1)

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang required')
    def test_actual_wasm_count_runner_provides_entropy(self):
        # Exercise the actual instrumented count runner with its production
        # runtime. Native profiling depends on OS performance-counter access.
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                bench_changed, 'probe_native_programs', return_value={}):
            _, counts = bench_changed.probe_programs(
                programs.ROOT, Path(directory), ('random-fill',), ('tiny',))
        for engine in ('direct', 'clang'):
            with self.subTest(engine=engine):
                prefix = f'random-fill tiny {engine}'
                self.assertEqual(counts[f'{prefix} result'], '0 12288')
                self.assertGreater(counts[f'{prefix} executed total'], 0)


if __name__ == '__main__':
    unittest.main()
