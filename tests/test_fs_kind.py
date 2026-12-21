"""A file classification describes the held descriptor without consuming it."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports
from scripts.check_wasi import wasi_command

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/fs-kind.crk'
PROVIDER = ROOT / 'tests/fixtures/fs-kind-provider.crk'
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
RUNTIME = ROOT / 'runtime/js/wasm-runtime.mjs'


class FileKindTests(unittest.TestCase):
    def run_ok(self, command, folder):
        run = subprocess.run(command, cwd=folder, stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        return run.stdout

    def build(self, source, out, backend, *flags):
        self.run_ok([sys.executable, ROOT / 'crank', 'build', source, '-o', out,
                     '--target', 'wasm', '--wasm-backend', backend, *flags], ROOT)
        return out / 'module.wasm'

    def test_open_path_classifies_regular_files_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'held'
                path.write_bytes(b'\x01\x02')
                self.assertEqual(self.run_ok([sys.executable, ROOT / 'crank', 'run',
                                              '--backend', backend, PROVIDER], folder), b'Regular\n')
                self.assertEqual(path.read_bytes(), b'\x01\x02')

    def test_regular_files_preserve_rights_position_and_contents(self):
        # The private Node adapter supports Linux and macOS with the addon.
        # The Windows native target has no core:dir runtime; the interpreter
        # reports Unavailable. WASI exercises the write and append handles on
        # that platform, and the path-open test above covers every backend.
        if sys.platform == 'win32':
            with tempfile.TemporaryDirectory() as folder:
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run',
                                      '--backend', 'interpreter', FIXTURE], cwd=folder,
                                     capture_output=True, timeout=300)
                self.assertEqual((run.returncode, run.stdout),
                                 (1, b'the host gives the program no file access\n'), run.stderr.decode())
                run = subprocess.run([sys.executable, ROOT / 'crank', 'check',
                                      '--target', 'windows-msvc', FIXTURE], cwd=folder,
                                     capture_output=True, timeout=300)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(b'E208', run.stderr)
                self.assertEqual(list(Path(folder).iterdir()), [])
            return
        addon = sys.platform == 'darwin' and os.environ.get('CRANK_NODE_DIR_ADDON')
        backends = BACKENDS if sys.platform == 'linux' or addon else BACKENDS[:2]
        for backend in backends:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                self.assertEqual(self.run_ok([sys.executable, ROOT / 'crank', 'run',
                                              '--backend', backend, FIXTURE], folder), b'ok\n')
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_regular_files_under_wasi(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / 'root'
                root.mkdir()
                module = self.build(FIXTURE, Path(folder) / 'out', backend, '--wasi')
                for host, command in (
                    ('node', ['node', ROOT / 'tools/wasi-run.mjs', f'--dir={root}::.', module]),
                    ('reference', wasi_command(module, folder=root)),
                ):
                    with self.subTest(host=host):
                        self.assertEqual(self.run_ok(command, root), b'ok\n')
                        self.assertEqual(list(root.iterdir()), [])

    def test_wasi_file_kind_and_entropy_share_one_module(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / 'root'
                root.mkdir()
                (root / 'held').write_bytes(b'abc')
                module = self.build(FIXTURE.with_name('fs-kind-entropy.crk'),
                                    Path(folder) / 'out', backend, '--wasi')
                imports = wasm_imports(module.read_bytes())
                self.assertIn((WASI_MODULE, 'fd_filestat_get'), imports)
                self.assertIn((WASI_MODULE, 'random_get'), imports)
                self.run_ok(wasi_command(module, folder=root), root)
                self.assertEqual((root / 'held').read_bytes(), b'abc')

    def test_node_adapter_classifies_held_objects_and_refuses_invalid_handles(self):
        script = """
import assert from 'node:assert/strict';
import {openSync, closeSync, writeFileSync, mkdirSync, renameSync} from 'node:fs';
const {nodeFiles} = await import(process.argv[1]);
writeFileSync('held', 'abc');
const fd = openSync('held', 'r');
try {
    assert.equal(nodeFiles.kind(fd), 0);
    if (process.platform !== 'win32') {
        renameSync('held', 'old');
        mkdirSync('held');
        assert.equal(nodeFiles.kind(fd), 0);
        const dir = openSync('held', 'r');
        try { assert.equal(nodeFiles.kind(dir), 1); } finally { closeSync(dir); }
        const device = openSync('/dev/null', 'r');
        try { assert.equal(nodeFiles.kind(device), 1); } finally { closeSync(device); }
    }
} finally { closeSync(fd); }
assert.equal(nodeFiles.kind(fd), -1);
assert.equal(nodeFiles.kind(-1), -1);
assert.equal(nodeFiles.kind(2147483647), -1);
"""
        with tempfile.TemporaryDirectory() as folder:
            self.run_ok(['node', '--input-type=module', '-e', script,
                         (RUNTIME.parent / 'wasm-node-files.mjs').as_uri()], folder)

    def test_node_without_directory_support_still_classifies_open_files(self):
        # #239 makes unavailable directory listings a typed error. Exercise
        # that fallback and a held file query within the same hosted instance.
        source = """
import "core:dir"
import "core:fs"
import "core:host"
fn main(system: host.Host) -> fs.Error!void {
    mut file = try fs.open_path(system.anywhere, "held")
    defer fs.discard(move file)
    let root = try dir.open_path(system.anywhere, ".")
    defer dir.discard(move root)
    mut space = system_allocator()
    mut byte = [1]u8 { 0 }
    assert_equal(try fs.read(mut file, mut byte), 1)
    assert_equal(byte[0], 1)
    assert_equal(try fs.kind(ref file), fs.Kind.Regular)
    let listed = dir.entries(root, mut space) catch |why| {
        assert(why == fs.Error.Unavailable)
        assert_equal(try fs.kind(ref file), fs.Kind.Regular)
        assert_equal(try fs.read(mut file, mut byte), 1)
        assert_equal(byte[0], 2)
        print("ok")
        return
    }
    print(dir.count(listed))
}
"""
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
delete process.env.CRANK_NODE_DIR_ADDON;
Object.defineProperty(process, 'platform', {value: 'darwin'});
const {instantiate} = await import(process.argv[1]);
const {nodeFiles} = await import(process.argv[2]);
// Use a synthetic directory handle so the fallback reaches dir_list even
// where the underlying OS refuses to open a directory as a file descriptor.
const directoryHandle = 0x7fffffff;
let listings = 0, closed = 0, output = '';
const files = {...nodeFiles,
    openPath(path, directory) { return directory ? directoryHandle : nodeFiles.openPath(path, false); },
    list(handle) { assert.equal(handle, directoryHandle); listings++; return nodeFiles.list(handle); },
    close(handle) { if (handle === directoryHandle) { closed++; return 0; } return nodeFiles.close(handle); },
};
const instance = await instantiate(readFileSync(process.argv[3]), text => { output += text; }, {files});
assert.equal(instance.exports.uni_run(), 0);
assert.equal(output, 'ok\\n');
assert.equal(listings, 1);
assert.equal(closed, 1);
"""
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / 'held').write_bytes(b'\x01\x02')
                path = root / 'fallback.crk'
                path.write_text(source)
                module = self.build(path, root / 'out', backend)
                self.run_ok(['node', '--input-type=module', '-e', script, RUNTIME.as_uri(),
                             (RUNTIME.parent / 'wasm-node-files.mjs').as_uri(), module], root)
                self.assertEqual((root / 'held').read_bytes(), b'\x01\x02')

    def test_wasi_filetype_and_errno_mapping(self):
        # Override the descriptor stat after the first read, leaving the
        # earlier open and its checks to the actual WASI provider.
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {WASI} from 'node:wasi';
const module = new WebAssembly.Module(readFileSync(process.argv[1]));
for (const [type, errno] of [[4, 0], [3, 0], [0, 0], [255, 0],
                             [0, 76], [0, 52], [0, 8]]) {
    const wasi = new WASI({version: 'preview1', args: ['kind'],
                           preopens: {'.': process.cwd()}, returnOnExit: true});
    const host = wasi.wasiImport;
    let memory, read = false, queried = false;
    const imports = {...host,
        fd_read(...args) { read = true; return host.fd_read(...args); },
        fd_filestat_get(fd, out) {
            if (!read) return host.fd_filestat_get(fd, out);
            queried = true;
            if (errno) return errno;
            const result = host.fd_filestat_get(fd, out);
            assert.equal(result, 0);
            new DataView(memory.buffer).setUint8(out + 16, type);
            return 0;
        },
    };
    const instance = new WebAssembly.Instance(module, {wasi_snapshot_preview1: imports});
    memory = instance.exports.memory;
    assert.equal(wasi.start(instance), 0);
    assert.ok(queried);
}
"""
        expected = ['Regular', 'Other', 'Unavailable', 'Unavailable',
                    'PermissionDenied', 'Unavailable', 'ReadFailed']
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / 'held').write_bytes(b'\x01\x02')
                module = self.build(PROVIDER, root / 'out', backend, '--wasi')
                run = self.run_ok(['node', '--input-type=module', '-e', script, module], root)
                self.assertEqual([line.split('.')[-1] for line in run.decode().splitlines()], expected)

    def test_unused_kind_does_not_import_host_operation(self):
        source = '''
import "core:fs"
import "core:host"
fn main(system: host.Host) -> fs.Error!void {
    let file = try fs.open_path(system.anywhere, "held")
    try fs.close(move file)
}
'''
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                path = root / 'unused.crk'
                path.write_text(source)
                module = self.build(path, root / 'out', backend)
                imports = wasm_imports(module.read_bytes())
                self.assertIn(('env', 'path_open'), imports)
                self.assertNotIn(('env', 'file_kind'), imports)

    def test_provider_statuses_validate_and_preserve_position(self):
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const module = readFileSync(process.argv[2]);
async function guest(kind) {
    let output = '', position = 0, closed = 0;
    const files = {
        openPath() { return 73; },
        read(handle, into) {
            assert.equal(handle, 73);
            assert.equal(into.length, 1);
            into[0] = ++position;
            return 1;
        },
        close(handle) { assert.equal(handle, 73); closed++; return 0; },
    };
    if (kind) files.kind = handle => { assert.equal(handle, 73); return kind(); };
    const instance = await instantiate(module, text => { output += text; }, {files});
    return {run: instance.exports.uni_run, result: () => [output.trim(), position, closed]};
}
for (const [kind, expected] of [
    [() => 0, 'Regular'], [() => 1, 'Other'], [undefined, 'Unavailable'],
    [() => -2, 'Unavailable'], [() => -5, 'PermissionDenied'],
    [() => -1, 'ReadFailed'], [() => -3, 'ReadFailed'],
    [() => 2, 'ReadFailed'], [() => -2147483648, 'ReadFailed'],
]) {
    const g = await guest(kind);
    assert.equal(g.run(), 0);
    const [name, position, closed] = g.result();
    assert.equal(name.split('.').at(-1), expected);
    assert.equal(position, 2);
    assert.equal(closed, 1);
}
for (const bad of [() => undefined, () => 1.5, () => NaN, () => true,
                   () => 1n, () => 2 ** 31, () => Promise.resolve(0)]) {
    const g = await guest(bad);
    assert.throws(g.run, TypeError);
}
"""
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                module = self.build(PROVIDER, Path(folder) / 'out', backend)
                self.run_ok(['node', '--input-type=module', '-e', script,
                             RUNTIME.as_uri(), module], folder)


if __name__ == '__main__':
    unittest.main()
