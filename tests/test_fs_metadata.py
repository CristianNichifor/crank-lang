"""core.fs size and resize: the same answers on every backend and under --wasi."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/fs-metadata.crk'
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
EXPECTED = b'12\n5\n8\n8\n8 104 111 0 0\nfile is not writable\n'


class FileMetadataTests(unittest.TestCase):
    def test_size_and_resize_agree_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     cwd=folder, capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, EXPECTED)
                self.assertEqual(list(Path(folder).iterdir()), [])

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
