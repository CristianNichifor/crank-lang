"""The effects CLI reports lowered-IR summaries without executing programs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class FunctionEffectsCliTests(unittest.TestCase):
    def run_cli(self, source_text):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'program.crk'
            source.write_text(source_text)
            return subprocess.run([sys.executable, ROOT / 'crank', 'effects', source],
                                  capture_output=True, text=True, timeout=20)

    def test_valid_report_is_deterministic_and_observational(self):
        source = 'fn scalar(x:i32)->i32 {return x} fn main()->i32 {return 0}'
        first = self.run_cli(source)
        second = self.run_cli(source)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        report = json.loads(first.stdout)
        self.assertEqual((report['schema'], report['version']), ('uni.function_effects', 2))
        self.assertIn('Informational', report['scope'])
        self.assertEqual(sorted(report['functions']), ['main', 'scalar'])
        self.assertFalse(report['functions']['scalar']['may_mutable_state'])
        self.assertEqual(report['functions']['scalar']['uses'], {})

    def test_malformed_source_keeps_checker_error_status(self):
        result = self.run_cli('fn main( {')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')
        self.assertTrue(result.stderr)

    def test_foreign_call_is_reported_without_invoking_foreign_code(self):
        result = self.run_cli('extern "C" fn foreign_value(x:i32)->i32; '
                              'fn main()->i32 {unsafe {return foreign_value(1)}}')
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report['functions']['main']['may_foreign'])
        self.assertTrue(report['functions']['main']['may_unknown'])
        self.assertEqual(report['functions']['main']['uses'],
                         {'extern': ['main', 'foreign_value'], 'unsafe': ['main', 'unsafe']})


if __name__ == '__main__':
    unittest.main()
