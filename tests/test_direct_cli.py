"""The experimental backend is explicit and usable without a C toolchain."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DirectCliTests(unittest.TestCase):
    def run_cli(self, *args, env=None):
        return subprocess.run([sys.executable, ROOT / 'crank', *map(str, args)],
                              capture_output=True, text=True, timeout=20, env=env)

    def test_build_without_path_toolchain_and_invalid_options(self):
        with tempfile.TemporaryDirectory() as temp:
            source, output = Path(temp) / 'main.crk', Path(temp) / 'out'
            source.write_text('fn main() -> i32 { return 7 }')
            args = ('build', source, '--target', 'wasm', '--wasm-backend', 'direct', '-o', output)
            result = self.run_cli(*args, env={**os.environ, 'PATH': ''})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((output / 'module.wasm').read_bytes()[:8], b'\0asm\1\0\0\0')
            self.assertFalse((output / 'module.c').exists())
            debug = (output / 'module.wasm').read_bytes()
            self.assertEqual(self.run_cli(*args, '--release').returncode, 0)
            release = (output / 'module.wasm').read_bytes()
            self.assertIn(b'trap_report', debug)
            self.assertNotIn(b'trap_report', release)
            self.assertLess(len(release), len(debug))
            self.assertEqual(self.run_cli('build', source, '--wasm-backend', 'direct').returncode, 1)

    @unittest.skipUnless(shutil.which('node'), 'Node is not installed')
    def test_run_exit_status_and_embedded_tests(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'direct-cli-status.crk'
            source.write_text('fn main() -> i32 { return 7 } test "works" { assert(true) }')
            result = self.run_cli('run', source, '--backend', 'direct-wasm')
            self.assertEqual(result.returncode, 7, result.stderr)
            result = self.run_cli('test', source, '--backend', 'direct-wasm')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('PASS [direct-wasm] works', result.stdout)
            source.write_text('fn main() { print(1) }')
            result = self.run_cli('run', source, '--backend', 'direct-wasm')
            self.assertEqual((result.returncode, result.stdout), (0, '1\n'))
            source.write_text('fn main() using IO {}')
            result = self.run_cli('run', source, '--backend', 'direct-wasm')
            self.assertEqual(result.returncode, 1)
            self.assertIn('W001', result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node is not installed')
    def test_wasm_host_formats_unsigned_scalar_exports(self):
        with tempfile.TemporaryDirectory() as temp:
            source, output = Path(temp) / 'main.crk', Path(temp) / 'out'
            source.write_text('export extern "C" fn wide() -> u64 { return 18446744073709551615 } '
                              'export extern "C" fn narrow() -> u32 { return 4294967295 }')
            result = self.run_cli('build', source, '--target', 'wasm', '--wasm-backend', 'direct', '-o', output)
            self.assertEqual(result.returncode, 0, result.stderr)
            for name, expected in [('wide', '18446744073709551615'), ('narrow', '4294967295')]:
                run = subprocess.run(['node', ROOT / 'runtime/js/wasm-call.mjs', output, name],
                                     capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.strip(), expected)
