"""The opt-in worker command runs once and leaves ordinary Wasm unchanged."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.doc_tests import examples

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = examples(ROOT / 'docs/reference/wasm-workers.md')[0].source
TOOLCHAIN = all(shutil.which(name) for name in ('clang', 'wasm-ld', 'node'))


class WasmWorkersCliTests(unittest.TestCase):
    def cli(self, folder, *args):
        return subprocess.run([sys.executable, ROOT / 'crank', *args], cwd=folder,
                              capture_output=True, text=True, timeout=60)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_worker_result_and_scalar_default(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'worker example.crk'
            source.write_text(PROGRAM.replace('return 0', 'return -37'))
            result = self.cli(folder, 'run-wasm-workers', source.name)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)
            self.assertEqual((row['result'], row['submissions']), (-37, 1))
            self.assertGreater(row['threadId'], 0)
            plain = self.cli(folder, 'build', source.name, '--target', 'wasm', '-o', 'plain')
            self.assertEqual(plain.returncode, 0, plain.stderr)
            module = (Path(folder) / 'plain/module.wasm').read_bytes()
            self.assertNotIn(b'start_worker', module)
            self.assertNotIn(b'run_peer', module)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_peer_trap_wakes_join_and_identifies_failing_group(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'peer.crk'
            # The first pair succeeds. In the next pair only the peer sees
            # limit == 18. No result or completion report may escape.
            program = PROGRAM.replace('return sum', 'return 120 / (18 - limit)', 1)
            program = program.replace('let result =', 'let warmup = compute(task.parallel(host), 14) catch return 1\n'
                                                      '    let result =')
            source.write_text(program)
            result = self.cli(folder, 'run-wasm-workers', source.name)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            self.assertIn('Wasm worker trapped in task group 2', result.stderr)
            self.assertNotIn('Traceback', result.stderr)

    @unittest.skipUnless(TOOLCHAIN, 'needs Clang, wasm-ld and Node')
    def test_invocation_timeout_discards_result_and_next_run_is_fresh(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'timed.crk'
            source.write_text(PROGRAM)
            result = self.cli(folder, 'run-wasm-workers', source.name, '--timeout-ms', '1')
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            self.assertIn('Wasm worker invocation exceeded 1 ms', result.stderr)
            fresh = self.cli(folder, 'run-wasm-workers', source.name, '--timeout-ms', '30000')
            self.assertEqual(fresh.returncode, 0, fresh.stderr)
            self.assertEqual(json.loads(fresh.stdout)['result'], 0)

    def test_bad_deadline_rejected_before_build(self):
        from crank_lang.backends.c import wasm_tasks
        with patch.object(wasm_tasks, 'build') as build:
            for ms in (-1, 0, 30001):
                with self.assertRaisesRegex(ValueError, '--timeout-ms'):
                    wasm_tasks.run(object(), timeout_ms=ms)
            build.assert_not_called()

    def test_refuse_io_and_invalid_source(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'bad.crk'
            for change, reason in [('print(123)', 'unsupported host effects: output'),
                                   ('return unknown_value', 'E101')]:
                source.write_text(PROGRAM.replace('return 0', change + '\n    return 0'))
                result = self.cli(folder, 'run-wasm-workers', source.name)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertIn(reason, result.stderr)
                self.assertNotIn('Traceback', result.stderr)

    def test_failed_launch_has_no_scalar_retry(self):
        from crank_lang.backends.c import wasm_tasks
        with patch.object(wasm_tasks, 'build') as build, \
                patch.object(wasm_tasks, 'command', side_effect=ValueError('lost worker report')) as launch:
            with self.assertRaisesRegex(ValueError, 'lost worker report'):
                wasm_tasks.run(object())
            build.assert_called_once()
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0], 'node')
