"""Cancellation is a separate, explicitly granted WASI 0.2 input pollable."""
from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from crank_lang.tooling.wasm_preopen_streams import _stdin_signal

ROOT = Path(__file__).resolve().parents[1]
FILTER = ROOT / 'tests/fixtures/wasi-stream-filter.crk'
CLI = [sys.executable, str(ROOT / 'crank'), 'run-wasi-filter']


class CancellationGrantTests(unittest.TestCase):
    def test_conflicting_input_grant_precedes_compilation(self):
        result = subprocess.run([*CLI, 'missing.crk', '--limit', '8', '--allow-stdin', '--allow-stdout',
                                 '--cancel-stdin'], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(b'--cancel-stdin requires --preopen-files', result.stderr)
        self.assertNotIn(b'missing.crk', result.stderr)


@unittest.skipUnless(find_spec('wasmtime'), 'requires Python Wasmtime')
class WasiCancellationTests(unittest.TestCase):
    def test_drop_order_on_subscription_and_transfer_failures(self):
        drops = []

        class Owner:
            def __init__(self, label):
                self.label = label

            def drop(self, store):
                drops.append(self.label)

        for fails in (True, False):
            with self.subTest(subscription_fails=fails):
                drops.clear()
                calls = [Owner('stdin'), ValueError('subscribe') if fails else Owner('pollable')]
                with patch('crank_lang.tooling.wasm_preopen_streams._instantiate'), \
                        patch('crank_lang.tooling.wasm_held_streams._call', side_effect=calls), \
                        self.assertRaisesRegex(ValueError, 'subscribe' if fails else 'transfer'):
                    with _stdin_signal(None, None, None):
                        raise ValueError('transfer')
                self.assertEqual(drops, ['stdin'] if fails else ['pollable', 'stdin'])

    def test_live_cancellation_during_file_transfer(self):
        for backend in ('direct', 'clang'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as root:
                data = b'ab' * 32768
                Path(root, 'input').write_bytes(data)
                output = Path(root, 'output')
                command = [*CLI, str(FILTER), '--preopen-files', root, 'input', root, 'output',
                           '--wasm-backend', backend, '--limit', '2', '--frames', '32768',
                           '--timeout-ms', '30000', '--cancel-stdin']
                with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as process:
                    try:
                        deadline = time.monotonic() + 30
                        while process.poll() is None and time.monotonic() < deadline:
                            if output.exists() and output.stat().st_size:
                                break
                            time.sleep(0.005)
                        # Keep the writer open. Data alone must cancel.
                        if process.poll() is None:
                            process.stdin.write(b'stop')
                            process.stdin.flush()
                        process.wait(timeout=60)
                        stdout, stderr = process.communicate(timeout=60)
                    finally:
                        if process.poll() is None:
                            process.kill()
                    self.assertEqual(process.returncode, 1, stderr)
                    self.assertEqual(stdout, b'')
                    progress = json.loads(stderr)
                    self.assertEqual(progress['status'], 'cancelled')
                    self.assertGreater(progress['accepted'], 0)
                    self.assertLess(progress['accepted'], len(data))
                    self.assertEqual(output.read_bytes(), data[:progress['accepted']].upper())
                    self.assertIn(progress['consumed'] - progress['accepted'], (0, 2))

    def test_stdin_eof_is_cancellation(self):
        with tempfile.TemporaryDirectory() as root:
            data = b'data' * 1024
            Path(root, 'input').write_bytes(data)
            result = subprocess.run([*CLI, str(FILTER), '--preopen-files', root, 'input', root, 'new',
                                     '--cancel-stdin', '--limit', '4', '--frames', '1024'],
                                    input=b'', capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(result.stderr)['status'], 'cancelled')
            self.assertEqual(result.stdout, b'')
