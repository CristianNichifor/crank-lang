"""Public file grants on the WASI filter command."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FILTER = ROOT / 'tests/fixtures/wasi-stream-filter.crk'


def invoke(source, *options):
    return subprocess.run([sys.executable, str(ROOT / 'crank'), 'run-wasi-filter', str(source),
                           '--limit', '3', '--frames', '2', *options], input=b'wrong stream',
                          capture_output=True, timeout=30)


class PreopenCLI(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, 'mkfifo') and importlib.util.find_spec('wasmtime'),
                         'requires FIFOs and Wasmtime Python bindings')
    def test_fifo_input_is_rejected_without_waiting_for_a_writer(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkfifo(Path(root, 'pipe'))
            result = invoke(FILTER, '--preopen-files', root, 'pipe', root, 'result')
            self.assertEqual(result.returncode, 1)
            self.assertIn(b'expected a regular input file', result.stderr)
            self.assertFalse(Path(root, 'result').exists())

    def test_validate_grants_before_compilation_or_optional_dependencies(self):
        for extra in ('--allow-stdin', '--allow-stdout'):
            with self.subTest(extra=extra):
                result = invoke('missing.crk', '--preopen-files', '.', 'a', '.', 'b', extra)
                self.assertEqual(result.returncode, 2)
                self.assertIn(b'--preopen-files', result.stderr)
                self.assertIn(extra.encode(), result.stderr)
                self.assertNotIn(b'missing.crk', result.stderr)
        for args in (('', 'a', '.', 'b'), ('.', '../a', '.', 'b'), ('.', 'a', '.', 'sub/b')):
            with self.subTest(args=args):
                result = invoke('missing.crk', '--preopen-files', *args)
                self.assertEqual(result.returncode, 1)
                self.assertRegex(result.stderr.decode(), 'single filename|directory paths')
                self.assertNotIn(b'missing.crk', result.stderr)
                self.assertEqual(result.stdout, b'')

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs Wasmtime Python bindings')
    def test_bounded_file_transfer_and_exclusive_creation(self):
        with tempfile.TemporaryDirectory() as root:
            src, dst = Path(root, 'input dir'), Path(root, 'output dir')
            src.mkdir()
            dst.mkdir()
            data = b'ab\x00cdeextra'
            (src / 'bytes').write_bytes(data)
            for backend in ('direct', 'clang'):
                if backend == 'clang' and not shutil.which('clang'):
                    continue
                with self.subTest(backend=backend):
                    result = invoke(FILTER, '--wasm-backend', backend, '--preopen-files', src, 'bytes', dst, backend)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, b'')
                    self.assertEqual(json.loads(result.stderr), dict(consumed=6, accepted=6, status='complete'))
                    self.assertEqual((dst / backend).read_bytes(), data[:6].upper())
                    self.assertEqual((src / 'bytes').read_bytes(), data)
            for name, output, error in [('missing', 'new', b'no-entry'), ('bytes', 'direct', b'exist')]:
                with self.subTest(name=name):
                    result = invoke(FILTER, '--preopen-files', src, name, dst, output)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(error, result.stderr)
                    self.assertNotIn(b'Traceback', result.stderr)
                    self.assertEqual(result.stdout, b'')
            self.assertFalse((dst / 'new').exists())
            self.assertEqual((dst / 'direct').read_bytes(), data[:6].upper())
