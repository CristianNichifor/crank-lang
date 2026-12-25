"""End-to-end file grant checks for both worker emitters."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures'
NODE_FILE_GRANTS = shutil.which('node') and sys.platform in ('linux', 'darwin', 'win32')
WINDOWS_DIRECTORY = sys.platform == 'win32' and os.environ.get('CRANK_NODE_DIR_ADDON')
DIRECTORY_GRANTS = sys.platform == 'linux' or (
    sys.platform in ('darwin', 'win32') and bool(os.environ.get('CRANK_NODE_DIR_ADDON')))
BACKENDS = ('direct', 'clang') if all(shutil.which(name) for name in ('clang', 'wasm-ld')) else ('direct',)

WRITE_GATE = """
const fs = require('node:fs');
const {syncBuiltinESMExports} = require('node:module');
const {isMainThread, getEnvironmentData, setEnvironmentData} = require('node:worker_threads');
if (isMainThread) setEnvironmentData('write gate', new SharedArrayBuffer(4));
const arrivals = new Int32Array(getEnvironmentData('write gate'));
const write = fs.writeSync;
fs.writeSync = function(fd, buffer, ...args) {
    if (buffer?.buffer instanceof SharedArrayBuffer) {
        Atomics.add(arrivals, 0, 1);
        Atomics.notify(arrivals, 0);
        if (Atomics.wait(arrivals, 0, 1, 20000) === 'timed-out')
            throw new Error('the other write did not run concurrently');
    }
    return write.call(this, fd, buffer, ...args);
};
syncBuiltinESMExports();
"""

TRACK_PREOPENS = """
const fs = require('node:fs');
const {syncBuiltinESMExports} = require('node:module');
const open = fs.openSync, close = fs.closeSync;
const pending = new Set();
let opened = 0;
fs.openSync = function(path, ...args) {
    const fd = open.call(this, path, ...args);
    if (path === 'left' || path === 'right') {
        pending.add(fd);
        ++opened;
    }
    return fd;
};
fs.closeSync = function(fd) {
    close.call(this, fd);
    pending.delete(fd);
};
syncBuiltinESMExports();
process.on('exit', () => {
    if (opened) process.stderr.write('grant descriptors opened=' + opened + ' pending=' + pending.size + '\\n');
});
"""


@unittest.skipUnless(NODE_FILE_GRANTS, 'needs Node file grants')
class WorkerGrantParityTests(unittest.TestCase):
    def run_workers(self, folder, backend, name, *grants, preload=None, addon=True):
        env = os.environ.copy()
        if not addon:
            env.pop('CRANK_NODE_DIR_ADDON', None)
        if preload:
            (folder / 'observe.cjs').write_text(preload)
            env['NODE_OPTIONS'] = '--require "./observe.cjs"'
        return subprocess.run(
            [sys.executable, ROOT / 'crank', 'run-wasm-workers', FIXTURES / name,
             '--wasm-backend', backend, '--workers', '1', *grants],
            cwd=folder, env=env, capture_output=True, text=True, timeout=60,
        )

    @unittest.skipUnless(DIRECTORY_GRANTS, "needs descriptor-relative directory operations")
    def test_write_group_mutates_distinct_files_concurrently(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                output = root / 'output'
                output.mkdir()
                (output / 'left').write_bytes(b'L:')
                (output / 'right').write_bytes(b'R:')
                run = self.run_workers(root, backend, 'wasm-worker-file-writes.crk',
                                       '--write-dir', 'output', preload=WRITE_GATE if sys.platform == 'linux' else None)
                self.assertEqual(run.returncode, 0, run.stderr)
                report = json.loads(run.stdout)
                self.assertEqual((report['result'], report['submissions']), (17, 1))
                self.assertEqual(report['fileWritesByLane'], [1, 1])
                self.assertEqual((output / 'left').read_bytes(), b'L:caller')
                self.assertEqual((output / 'right').read_bytes(), b'R:worker')

    @unittest.skipUnless(DIRECTORY_GRANTS, "needs descriptor-relative directory operations")
    def test_directory_operations_and_symlink_boundary(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                output = root / 'output'
                output.mkdir()
                outside = root / 'outside'
                if sys.platform == 'win32':
                    outside.mkdir()
                    subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', 'output\\link', str(outside)],
                                   cwd=root, check=True, capture_output=True)
                    outside = outside / 'untouched'
                else:
                    (output / 'link').symlink_to(outside)
                outside.write_bytes(b'outside')
                run = self.run_workers(root, backend, 'wasm-worker-directory.crk',
                                       '--write-dir', 'output')
                self.assertEqual(run.returncode, 0, run.stderr)
                report = json.loads(run.stdout)
                self.assertEqual((report['result'], report['submissions']), (23, 1))
                self.assertEqual(sorted(p.name for p in (output / 'nested').iterdir()), ['final'])
                self.assertEqual((output / 'nested' / 'final').read_bytes(), b'directory payload')
                self.assertEqual(outside.read_bytes(), b'outside')

    def test_cross_mode_duplicate_rejects_and_closes_preopens(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                left = root / 'left'
                left.write_bytes(b'Ax')
                (root / 'right').hardlink_to(left)
                run = self.run_workers(root, backend, 'wasm-worker-file-reads.crk',
                                       '--read-file', 'left', '--read-file', 'right',
                                       preload=TRACK_PREOPENS, addon=False)
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, '')
                self.assertIn('duplicate --read-file identity', run.stderr)
                self.assertIn('grant descriptors opened=2 pending=0', run.stderr)
                self.assertEqual(left.read_bytes(), b'Ax')

                (root / 'right').unlink()
                (root / 'right').write_bytes(b'yB')
                fresh = self.run_workers(root, backend, 'wasm-worker-file-reads.crk',
                                         '--read-file', 'left', '--read-file', 'right')
                self.assertEqual(fresh.returncode, 0, fresh.stderr)
                report = json.loads(fresh.stdout)
                self.assertEqual((report['result'], report['submissions']), (131, 1))
                self.assertEqual(report['fileReadsByLane'], [1, 1])

    def test_read_grants_refuse_directory_and_ungranted_file(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / 'left').write_bytes(b'Ax')
                (root / 'right').write_bytes(b'yB')
                (root / 'directory').mkdir()
                run = self.run_workers(root, backend, 'wasm-worker-file-reads.crk',
                                       '--read-file', 'directory')
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, '')
                self.assertIn('--read-file requires a regular file', run.stderr)

                run = self.run_workers(root, backend, 'wasm-worker-file-reads.crk',
                                       '--read-file', 'left')
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, '')
                self.assertIn('no parallel group executed', run.stderr)

    @unittest.skipUnless(sys.platform == 'win32', 'needs Windows directory grant refusal')
    def test_windows_refuses_directory_grants(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / 'output').mkdir()
                run = self.run_workers(root, backend, 'wasm-worker-directory.crk',
                                       '--write-dir', 'output', addon=False)
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, '')
                self.assertIn('--write-dir on Windows requires CRANK_NODE_DIR_ADDON', run.stderr)
                self.assertEqual(list((root / 'output').iterdir()), [])


    @unittest.skipUnless(WINDOWS_DIRECTORY, 'needs the Windows Node directory addon')
    def test_windows_held_directory_rights_identity_and_cursor(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'output').mkdir()
            (root / 'output' / 'file').write_bytes(b'ABC')
            subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', 'alias', str(root / 'output')],
                           cwd=root, check=True, capture_output=True)
            module = (ROOT / 'runtime' / 'js' / 'wasm-task-files.mjs').as_uri()
            source = f"""
import assert from 'node:assert/strict';
import {{renameSync}} from 'node:fs';
import {{fileImports, preopen}} from {json.dumps(module)};
assert.throws(() => preopen(['--read-dir', 'output', '--write-dir', 'alias'], 1),
    /duplicate --write-dir identity/);
renameSync('output', 'moved');
renameSync('moved', 'output');
const memory = new WebAssembly.Memory({{initial: 1, maximum: 1, shared: true}});
const data = Buffer.from(memory.buffer);
const name = text => {{ data.write(text); return Buffer.byteLength(text); }};
const opened = preopen(['--read-dir', 'output', '--read-file', 'output/file'], 1);
try {{
    const host = fileImports(memory, opened.grants);
    const dir = host.path_open(0, name('output'), 1);
    const explicit = host.path_open(0, name('output/file'), 0);
    const file = host.dir_open(dir, 0, name('file'), 0);
    assert.ok(dir > 0 && file > 0 && explicit > 0);
    data.writeInt32LE(file, 0);
    data.writeInt32LE(explicit, 4);
    assert.equal(host.file_group_safe(0, 2), 0);
    assert.equal(host.dir_create(dir, 0, name('new'), 1), -12);
    assert.equal(host.file_write(file, 0, name('x')), -12);
    assert.equal(host.dir_open(dir, 0, name('../outside'), 0), -10);
    assert.equal(host.file_read_at(file, 0, 1, 2n), 1);
    assert.equal(data[0], 67);
    assert.equal(host.file_read(file, 0, 1), 1);
    assert.equal(data[0], 65);
    assert.equal(host.dir_list(dir, 0, 64), 6);
    assert.deepEqual([...data.subarray(0, 6)], [102, 102, 105, 108, 101, 0]);
}} finally {{
    opened.dispose();
}}
const writable = preopen(['--write-dir', 'output'], 1);
try {{
    const host = fileImports(memory, writable.grants);
    const dir = host.path_open(0, name('output'), 1);
    assert.equal(host.file_sync(dir), -13);
    const file = host.dir_create(dir, 0, name('new'), 1);
    assert.ok(file > 0);
    assert.equal(host.file_write(file, 0, name('data')), 0);
    assert.equal(host.file_sync(file), 0);
}} finally {{
    writable.dispose();
}}
renameSync('output', 'moved');
"""
            run = subprocess.run(['node', '--input-type=module', '-e', source], cwd=root,
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual((root / 'moved' / 'new').read_bytes(), b'data')
