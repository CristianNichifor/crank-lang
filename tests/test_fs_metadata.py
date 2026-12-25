"""core.fs size and resize: the same answers on every backend and under --wasi."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.interpreter import os_dirs
from test_dir_entries import NODE_OPENS_FOLDERS

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/fs-metadata.crk'
APPEND = ROOT / 'tests/fixtures/fs-append.crk'
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
EXPECTED = b'12\n5\n8\n8\n8 104 111 0 0\nfile is not writable\n'


def appended(answer, size, contents):
    return f'synced\n{answer}\n{size}\n{contents}\nsynced\n'.encode()


CUT = appended('resized', 14, 'one\nthree\nA1B2')
# Node on Windows opens a file for appending without the right to cut it (HOST-ABI.md).
UNCUT = appended('Error.ResizeFailed', 18, 'one\ntwo\nthree\nA1B2')


class FileMetadataTests(unittest.TestCase):
    def test_append_then_sync_resize_and_append(self):
        for backend in (*BACKENDS, 'clang-wasi', 'direct-wasi'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / 'root'
                root.mkdir()
                command, expected = [sys.executable, ROOT / 'crank', 'run', '--backend', backend, APPEND], CUT
                if backend.endswith('-wasi'):
                    out = Path(folder) / 'out'
                    built = subprocess.run([sys.executable, ROOT / 'crank', 'build', APPEND, '-o', out, '--target', 'wasm', '--wasi',
                                            '--wasm-backend', backend.removesuffix('-wasi')], capture_output=True, text=True, timeout=300)
                    self.assertEqual(built.returncode, 0, built.stderr)
                    command = ['node', ROOT / 'tools/wasi-run.mjs', f'--dir={root}::.', out / 'module.wasm']
                    if sys.platform == 'win32': expected = UNCUT
                elif 'wasm' in backend and not NODE_OPENS_FOLDERS:
                    self.skipTest('descriptor-relative directory operations need the opt-in Node addon')
                run = subprocess.run(command, cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
                self.assertEqual((run.returncode, run.stdout), (0, expected), run.stderr.decode())

    @unittest.skipUnless(sys.platform == 'win32', 'opens a file again only on Windows')
    def test_a_resize_gives_a_file_for_reading_no_right_to_write(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'file'
            path.write_bytes(b'kept')
            with path.open('rb') as file, self.assertRaises(OSError):
                os_dirs.truncate(file.fileno(), 0)
            self.assertEqual(path.read_bytes(), b'kept')

    def test_size_and_resize_agree_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     cwd=folder, capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                if (sys.platform == 'win32' and backend in ('wasm', 'direct-wasm')
                        and not os.environ.get('CRANK_NODE_DIR_ADDON')):
                    # The ambient directory must be refused without a descriptor-relative host.
                    self.assertEqual(run.stdout, b'the host gives the program no file access\n')
                else:
                    self.assertEqual(run.stdout, EXPECTED)
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_metadata_with_explicit_file_handles(self):
        # The plain Windows Node runner cannot walk an
        # ambient directory. Supply just the three name operations from a
        # private host. Size, resize, reads, writes and close still go
        # through production backend code on real file descriptors.
        interpreter = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
import crank
from crank_lang.interpreter import os_dirs

def grant(root, name, mode):
    assert (root, name, mode) == (-1, b'meta.txt', 0)
    return 'meta.txt'

binary = getattr(os, 'O_BINARY', 0)
os_dirs.create = lambda *args: os.open(grant(*args), os.O_CREAT | os.O_EXCL | os.O_WRONLY | binary)
os_dirs.open_beneath = lambda *args: os.open(grant(*args), os.O_RDONLY | binary)
def remove(root, name, op):
    assert op == 1
    os.unlink(grant(root, name, 0))
    return 0
os_dirs.change = remove
crank.run()
"""
        node = r"""
import assert from 'node:assert/strict';
import {openSync, unlinkSync, readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const {nodeFiles} = await import(process.argv[2]);
function grant(root, name) {
    assert.equal(root, -1);
    assert.deepEqual(Buffer.from(name), Buffer.from('meta.txt'));
    return 'meta.txt';
}
const files = {
    ...nodeFiles,
    create(root, name, how) {
        assert.equal(how, 0);
        return openSync(grant(root, name), 'wx');
    },
    openBeneath(root, name, directory) {
        assert.ok(!directory);
        return openSync(grant(root, name), 'r');
    },
    change(root, name, op) {
        assert.equal(op, 1);
        unlinkSync(grant(root, name));
        return 0;
    },
};
const instance = await instantiate(readFileSync(process.argv[3]), text => process.stdout.write(text), {files});
process.exitCode = Number(instance.exports.uni_run());
"""
        js = ROOT / 'runtime/js'
        for backend in ('interpreter', 'clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / 'root'
                root.mkdir()
                if backend == 'interpreter':
                    command = [sys.executable, '-c', interpreter, ROOT, 'run', '--backend', backend, FIXTURE]
                else:
                    out = Path(folder) / 'out'
                    built = subprocess.run([sys.executable, ROOT / 'crank', 'build', FIXTURE, '-o', out,
                                            '--target', 'wasm', '--wasm-backend', backend],
                                           capture_output=True, text=True, timeout=180)
                    self.assertEqual(built.returncode, 0, built.stderr)
                    command = ['node', '--input-type=module', '-e', node, (js / 'wasm-runtime.mjs').as_uri(),
                               (js / 'wasm-node-files.mjs').as_uri(), out / 'module.wasm']
                run = subprocess.run(command, cwd=root, capture_output=True, timeout=120)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, EXPECTED, run.stderr.decode())
                self.assertEqual(list(root.iterdir()), [])

    def test_size_and_resize_agree_under_wasi(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                out, root = Path(folder) / 'out', Path(folder) / 'root'
                root.mkdir()
                built = subprocess.run([sys.executable, ROOT / 'crank', 'build', FIXTURE, '-o', out, '--target', 'wasm',
                                        '--wasi', '--wasm-backend', backend], capture_output=True, text=True, timeout=180)
                self.assertEqual(built.returncode, 0, built.stderr)
                run = subprocess.run(['node', ROOT / 'tools/wasi-run.mjs', f'--dir={root}::.', out / 'module.wasm'],
                                     cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, EXPECTED)
                self.assertEqual(list(root.iterdir()), [])

    def test_hosted_wasm_checks_size_and_resize_ranges(self):
        source = """
import "core:dir"
import "core:fs"
import "core:host"
import "core:path"

error Failure {
    include fs.Error,
    include path.Error,
}

fn main(system: host.Host) -> Failure!void {
    mut space = system_allocator()
    let at = try path.parse(mut space, "held")
    mut file = try dir.create(ref system.files, ref at)
    defer fs.discard(move file)
    for i in 0..5 {
        let size = fs.size(ref file) catch |why| {
            print(error_name(why))
            continue
        }
        print(size)
    }
    let lengths = [3]u64 { 9223372036854775807, 9223372036854775808, 18446744073709551615 }
    for length in view(lengths) {
        fs.resize(mut file, length) catch |why| {
            print(error_name(why))
            continue
        }
        print("resized")
    }
}
"""
        script = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const handle = 37, limit = 1n << 63n;
const sizes = [7, (1n << 53n) + 1n, limit - 1n, (1n << 64n) + 7n, -(1n << 64n) + 7n];
let output = '', closed = 0;
const lengths = [];
const files = {
    create() { return handle; },
    size(fd) { assert.equal(fd, handle); return sizes.shift(); },
    truncate(fd, length) { assert.equal(fd, handle); lengths.push(length); return 0; },
    close(fd) { assert.equal(fd, handle); closed++; return 0; },
};
const instance = await instantiate(readFileSync(process.argv[2]), text => { output += text; }, {files});
assert.equal(instance.exports.uni_run(), 0);
assert.deepEqual({output: output.trim().split('\n'), lengths, closed}, {
    output: ['7', '9007199254740993', '9223372036854775807',
             'Error.SizeFailed', 'Error.SizeFailed',
             'resized', 'Error.ResizeFailed', 'Error.ResizeFailed'],
    lengths: [limit - 1n],
    closed: 1,
});
"""
        runtime = (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri()
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                program = root / 'metadata.crk'
                program.write_text(source)
                out = root / 'out'
                built = subprocess.run([sys.executable, ROOT / 'crank', 'build', program, '-o', out,
                                        '--target', 'wasm', '--wasm-backend', backend],
                                       capture_output=True, text=True, timeout=180)
                self.assertEqual(built.returncode, 0, built.stderr)
                run = subprocess.run(['node', '--input-type=module', '-e', script, runtime, out / 'module.wasm'],
                                     capture_output=True, text=True, timeout=60)
                self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == '__main__':
    unittest.main()
