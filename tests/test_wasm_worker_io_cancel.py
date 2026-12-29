"""Cancellation retires the operation and leaves the worker invocation live."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from crank_lang.backends.shared import wasm_worker_windows as windows


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures'
BACKENDS = ('direct', 'clang') if shutil.which('clang') and shutil.which('wasm-ld') else ('direct',)


class StdinReadinessTests(unittest.TestCase):
    def test_busy_done_marker_retries_without_republishing_or_consuming_input(self):
        api = Mock()
        api.PeekNamedPipe.return_value = (1, 0)
        busy = PermissionError()
        busy.winerror = 32
        remove = shutil.rmtree
        with tempfile.TemporaryDirectory() as folder:
            mailbox = Path(folder)
            done = mailbox / 'read-done'
            (done / '.done').mkdir(parents=True)
            active = mailbox / 'read-next'
            active.mkdir()

            def retire(request):
                if (request / '.done').exists():
                    (request / '.done').rmdir()
                    raise busy
                remove(request)

            with patch.dict(sys.modules, {'_winapi': api}), patch.object(shutil, 'rmtree', retire):
                windows._publish_readiness(42, mailbox)
            self.assertFalse(done.exists())
            self.assertTrue((active / '1').is_dir())
            api.PeekNamedPipe.assert_called_once_with(42, 0)

    def test_cleanup_propagates_persistent_or_unrelated_errors(self):
        for code, attempts in ((32, 6), (5, 1)):
            error = PermissionError()
            error.winerror = code
            with patch.object(shutil, 'rmtree', side_effect=error) as remove:
                with self.assertRaises(PermissionError) as raised:
                    windows._retire_request(Path('read-done'))
                self.assertIs(raised.exception, error)
                self.assertEqual(remove.call_count, attempts)


@unittest.skipUnless(shutil.which('node'), 'needs Node')
class WasmWorkerCancellationTests(unittest.TestCase):
    def test_final_transfer_keeps_its_result_but_short_write_rechecks_deadline(self):
        module = (ROOT / 'runtime/js/wasm-task-files.mjs').as_uri()
        run = subprocess.run(
            ['node', '--input-type=module', '-'],
            input='''
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {syncBuiltinESMExports} from 'node:module';
import {hrtime} from 'node:process';
import {fileImports} from MODULE;

const shared = n => new Int32Array(new SharedArrayBuffer(n * 4));
const entries = shared(4);
const fd = 123;
entries.set([0, 1024, 3, fd]); // Directory-created handle with read and write rights.
const writes = shared(1);
const host = fileImports(new WebAssembly.Memory({initial: 1}), {
    entries, writes, reads: shared(1), streams: [fd, fd], streamLocks: shared(2), pollable: [true, true]
});
let now, accepted, calls;
const deadline = (100n + 2n) * 2n + 1n;
hrtime.bigint = () => now;
const original = fs.writeSync;
fs.writeSync = (handle, ...args) => {
    if (handle !== fd) return original(handle, ...args);
    ++calls;
    if (accepted === 'prefix') {
        accepted = 'error';
        return 2;
    }
    now = 101n;
    if (accepted === 'error') throw Object.assign(new Error('disk full'), {code: 'EIO'});
    return accepted;
};
const read = fs.readSync;
fs.readSync = (handle, ...args) => {
    if (handle !== fd) return read(handle, ...args);
    now = 101n;
    if (accepted === 'error') throw Object.assign(new Error('read failed'), {code: 'EIO'});
    return accepted;
};
syncBuiltinESMExports();

for (const write of [
    () => host.file_write_cancel(1024, 0, 4, deadline),
    () => host.stream_write_cancel(1, 0, 4, deadline),
]) {
    calls = 0;
    now = 99n;
    accepted = 2;
    assert.equal(write(), -2);
    assert.equal(calls, 1);
    now = 99n;
    accepted = 4;
    assert.equal(write(), 0);
    assert.equal(calls, 2);
    assert.equal(write(), -2);
    assert.equal(calls, 2);
    now = 99n;
    accepted = 'prefix';
    assert.equal(write(), -1);
    assert.equal(calls, 4);
}
assert.equal(writes[0], 1);

for (const receive of [
    () => host.file_read_cancel(1024, 0, 4, deadline),
    () => host.file_read_at_cancel(1024, 0, 4, 0n, deadline),
    () => host.read_cancel(0, 4, deadline),
]) {
    for (const result of [0, 2, 'error']) {
        now = 99n;
        accepted = result;
        assert.equal(receive(), result === 'error' ? -1 : result);
        assert.equal(receive(), -2);
    }
}

// The deadline can also expire waiting for a peer to release this handle.
entries[0] = 1;
now = 99n;
hrtime.bigint = () => now++;
assert.equal(host.file_read_cancel(1024, 0, 0, deadline), -2);
assert.equal(entries[0], 1);
'''.replace('MODULE', json.dumps(module)),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(run.returncode, 0, run.stderr)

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
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)

    @unittest.skipUnless(sys.platform in {"linux", "darwin", "win32"}, "needs supported standard input pipes")
    def test_worker_stdin_deadline_leaves_runner_live(self):
        self.check_stdin_deadline('wasm-worker-io-cancel.crk')

    @unittest.skipUnless(sys.platform in {"linux", "darwin", "win32"}, "needs supported standard input pipes")
    def test_worker_stdin_deadline_from_its_own_scope(self):
        self.check_stdin_deadline('wasm-worker-io-scope-deadline.crk')

    def check_stdin_deadline(self, fixture):
        for backend in BACKENDS:
            with self.subTest(backend=backend), subprocess.Popen(
                [sys.executable, ROOT / 'crank', 'run-wasm-workers', FIXTURES / fixture,
                 '--wasm-backend', backend, '--workers', '1', '--stdin', '--stderr',
                 '--timeout-ms', '30000'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            ) as run:
                # Keep the pipe empty until the guest reports its deadline.
                # A subsequent read must receive the first byte we send.
                marker = run.stderr.readline()
                self.assertEqual(marker, 'expired\n')
                stdout, stderr = run.communicate(input='x', timeout=45)
                self.assertEqual(run.returncode, 0, stderr)
                report = json.loads(stdout)
                self.assertEqual((report['result'], report['submissions']), (42, 1))
                self.assertGreater(report['threadId'], 0)

    @unittest.skipUnless(sys.platform in {"linux", "darwin", "win32"}, "needs supported file grants")
    def test_expired_file_read_preserves_sibling_result(self):
        self.check_file_reads('wasm-worker-file-cancel.crk', [1, 0])

    @unittest.skipUnless(sys.platform in {"linux", "darwin", "win32"}, "needs supported file grants")
    def test_expired_scope_gates_both_file_reads(self):
        self.check_file_reads('wasm-worker-file-scope-deadline.crk', [0, 0])

    @unittest.skipUnless(sys.platform in {"linux", "darwin", "win32"}, "needs supported file grants")
    def test_cancelled_file_reads_preserve_handles_for_retry(self):
        self.check_file_reads('wasm-worker-file-retry.crk', [2, 1], submissions=2)

    def check_file_reads(self, fixture, reads, submissions=1):
        if sys.platform == 'win32':
            self.assertEqual(set(BACKENDS), {'direct', 'clang'})
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                (folder / 'left').write_bytes(b'A')
                (folder / 'right').write_bytes(b'xB')
                run = subprocess.run(
                    [sys.executable, ROOT / 'crank', 'run-wasm-workers',
                     FIXTURES / fixture, '--wasm-backend', backend,
                     '--workers', '1', '--read-file', 'left', '--read-file', 'right'],
                    cwd=folder, capture_output=True, text=True, timeout=45,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                report = json.loads(run.stdout)
                self.assertEqual((report['result'], report['submissions']), (42, submissions))
                self.assertEqual(report['fileReadsByLane'], reads)
                self.assertGreater(report["threadId"], 0)

    def test_scope_deadline_requires_live_token_on_worker_io(self):
        source = (FIXTURES / 'wasm-worker-io-scope-deadline.crk').read_text()
        source = source.replace('mut into, token)', 'mut into, task.never_cancelled())')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'unobserved.crk'
            path.write_text(source)
            for backend in BACKENDS:
                with self.subTest(backend=backend):
                    run = subprocess.run(
                        [sys.executable, ROOT / 'crank', 'run-wasm-workers', path,
                         '--wasm-backend', backend, '--stdin', '--stderr'],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45,
                    )
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn('independent direct I/O', run.stderr)
