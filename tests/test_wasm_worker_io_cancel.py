"""Cancellation retires the operation and leaves the worker invocation live."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures'
BACKENDS = ('direct', 'clang') if shutil.which('clang') and shutil.which('wasm-ld') else ('direct',)


@unittest.skipUnless(shutil.which('node'), 'needs Node')
class WasmWorkerCancellationTests(unittest.TestCase):
    def test_wait_observes_deadline_and_accepts_a_later_operation(self):
        module = (ROOT / 'runtime/js/wasm-task-cancel.mjs').as_uri()
        run = subprocess.run(
            ['node', '--input-type=module', '-'],
            input=f'''
import assert from 'node:assert/strict';
import {{hrtime}} from 'node:process';
import {{operationCancellation}} from {json.dumps(module)};
assert.equal(operationCancellation(1n).wait(), -3);
assert.equal(operationCancellation(2n).wait(), -2);
assert.equal(operationCancellation(4n).wait(), -2);
assert.equal(operationCancellation(6n).status(), 0);

const deadline = hrtime.bigint() + 40_000_000n;
const active = operationCancellation((deadline + 2n) * 2n + 1n);
let result;
do {{ result = active.wait(); }} while (result === 0);
assert.equal(result, -2);
assert.ok(hrtime.bigint() >= deadline);
assert.equal(operationCancellation().status(), 0);
''',
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(run.returncode, 0, run.stderr)

    @unittest.skipUnless(sys.platform == "linux", "needs Linux nonblocking pipes")
    def test_worker_stdin_deadline_leaves_runner_live(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), subprocess.Popen(
                [sys.executable, ROOT / 'crank', 'run-wasm-workers', FIXTURES / 'wasm-worker-io-cancel.crk',
                 '--wasm-backend', backend, '--workers', '1', '--stdin',
                 '--timeout-ms', '5000'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            ) as run:
                # A writer stays connected and supplies no bytes. EOF would
                # otherwise complete the read before the deadline.
                try:
                    run.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    run.kill()
                    raise
                stdout, stderr = run.communicate()
                self.assertEqual(run.returncode, 0, stderr)
                report = json.loads(stdout)
                self.assertEqual((report['result'], report['submissions']), (42, 1))
                self.assertGreater(report['threadId'], 0)

    @unittest.skipUnless(sys.platform in {"linux", "darwin"}, "needs POSIX file grants")
    def test_expired_file_read_preserves_sibling_result(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                (folder / 'left').write_bytes(b'A')
                (folder / 'right').write_bytes(b'xB')
                run = subprocess.run(
                    [sys.executable, ROOT / 'crank', 'run-wasm-workers',
                     FIXTURES / 'wasm-worker-file-cancel.crk', '--wasm-backend', backend,
                     '--workers', '1', '--read-file', 'left', '--read-file', 'right'],
                    cwd=folder, capture_output=True, text=True, timeout=45,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                report = json.loads(run.stdout)
                self.assertEqual((report['result'], report['submissions']), (42, 1))
                self.assertEqual(report['fileReadsByLane'], [1, 0])
