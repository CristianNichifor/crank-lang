"""RSS observations must validate the same result as timed executions."""
import base64
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import benchmark_config
from tools.bench import benchmark_config_hashed
from tools.bench import benchmark_config_arena


class ConfigRssTests(unittest.TestCase):
    def test_native_rss_requires_exact_status_and_output(self):
        expected = (1, b'error\n')
        for harness in (benchmark_config, benchmark_config_hashed, benchmark_config_arena):
            for status, output in (expected, (0, expected[1]), (1, b'error')):
                result = SimpleNamespace(returncode=status, stdout=output, stderr=b'', peak_rss_kib=1234)
                with self.subTest(harness=harness.__name__, status=status, output=output), \
                     patch.object(harness, 'run_with_peak_rss', return_value=result):
                    if (status, output) == expected:
                        self.assertEqual(harness.collect_peak_rss(Path('/unused'), 'c', {}, b'x', expected), 1234)
                    else:
                        with self.assertRaises((AssertionError, RuntimeError)):
                            harness.collect_peak_rss(Path('/unused'), 'c', {}, b'x', expected)

    def test_kernel_zero_is_valid_but_missing_rss_is_rejected(self):
        for harness in (benchmark_config, benchmark_config_hashed, benchmark_config_arena):
            for rss in (0, -1, None, False):
                result = SimpleNamespace(returncode=0, stdout=b'ok', stderr=b'', peak_rss_kib=rss)
                with self.subTest(harness=harness.__name__, rss=rss), \
                     patch.object(harness, 'run_with_peak_rss', return_value=result):
                    if type(rss) is int and rss == 0:
                        self.assertEqual(harness.collect_peak_rss(Path('/unused'), 'c', {}, b'x', (0, b'ok')), 0)
                    else:
                        with self.assertRaises(RuntimeError):
                            harness.collect_peak_rss(Path('/unused'), 'c', {}, b'x', (0, b'ok'))

    def test_wasm_rss_checks_host_guest_output_and_consumption(self):
        expected = (1, b'error\n')
        record = {'status': 1, 'stdout_base64': base64.b64encode(expected[1]).decode(), 'consumed_bytes': 1}
        for harness in (benchmark_config, benchmark_config_hashed, benchmark_config_arena):
            for host_status, change in ((0, {}), (2, {}), (0, {'status': 0}),
                                        (0, {'stdout_base64': ''}), (0, {'consumed_bytes': 0})):
                result = SimpleNamespace(returncode=host_status, stdout=json.dumps({**record, **change}).encode(),
                                         stderr=b'', peak_rss_kib=2345)
                with self.subTest(harness=harness.__name__, host_status=host_status, change=change), \
                     patch.object(harness, 'run_with_peak_rss', return_value=result):
                    if host_status == 0 and not change:
                        self.assertEqual(harness.collect_peak_rss(Path('/unused'), 'direct-wasm', {'node': 'node'}, b'x', expected), 2345)
                    else:
                        with self.assertRaises((AssertionError, RuntimeError)):
                            harness.collect_peak_rss(Path('/unused'), 'direct-wasm', {'node': 'node'}, b'x', expected)


if __name__ == '__main__':
    unittest.main()
