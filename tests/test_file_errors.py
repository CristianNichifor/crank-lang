"""fs.Error and io.Error: every backend names the same cause (SPEC.md, "Why a file call failed")."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
FIXTURE = ROOT / 'tests/fixtures/host-file-causes.crk'
CLEAN = [FIXTURE, *(ROOT / 'tests/fixtures').glob('host-*.crk'), ROOT / 'examples/cli/main.crk',
         ROOT / 'benchmarks/programs/read-input/main.crk']
EXPECTED = """open plain ok
open missing NotFound
open denied PermissionDenied
open directory IsDirectory
open below file NotDirectory
open link loop SymbolicLink
open nul InvalidPath
open long InvalidPath
create directory IsDirectory
create in missing NotFound
create in denied PermissionDenied
create new ok
create new again AlreadyExists
create new over link AlreadyExists
read written NoReadRight
empty bounded read written NoReadRight
empty exact read written NoReadRight
write opened NoWriteRight
read failure ReadFailed
load failure ReadFailed
create over device NotRegularFile
load too large ReadTooLarge
beneath missing NotFound
beneath denied PermissionDenied
beneath directory IsDirectory
beneath file NotDirectory
beneath fifo NotRegularFile
beneath socket NotRegularFile
beneath link SymbolicLink
directory missing NotFound
directory denied PermissionDenied
directory file NotDirectory
directory link SymbolicLink
list too large ReadTooLarge
read stdout NoInputRight
write stdin NoOutputRight
""".splitlines()


def build_tree(root):
    (root / 'sub').mkdir()
    (root / 'closed').mkdir(mode=0)
    (root / 'plain.txt').write_text('plain\n')
    (root / 'denied').write_text('denied\n')
    (root / 'denied').chmod(0)
    (root / 'large').write_bytes(bytes(100))
    (root / 'loop').symlink_to('loop')
    (root / 'link').symlink_to('sub')
    os.mkfifo(root / 'pipe')
    # Bound by a short relative name: a socket path has a length limit.
    subprocess.run([sys.executable, '-c', "import socket; socket.socket(socket.AF_UNIX).bind('socket')"], cwd=root, check=True)


def causes(output):
    """Each line without the message, which follows the name of the variant."""
    lines = []
    for line in output.splitlines():
        before, named, after = line.partition(' Failure.')
        lines.append(before + ' ' + after.split(' ')[0] if named and not line.startswith('number') else line)
    return lines


class ExactReadTests(unittest.TestCase):
    exact = FIXTURE.with_name('fs-read-exact.crk')
    bounded = FIXTURE.with_name('fs-read-up-to.crk')

    def test_partial_eof_preserves_prefix_and_slice_bounds(self):
        for fixture, expected in ((self.exact, b'Error.ReadFailed'), (self.bounded, b'2')):
            for backend in BACKENDS:
                with self.subTest(backend=backend, fixture=fixture.name), tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / 'held'
                    path.write_bytes(b'abcde')
                    run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, fixture],
                                         cwd=folder, capture_output=True, timeout=300)
                    self.assertEqual(run.returncode, 0, run.stderr.decode())
                    self.assertEqual(run.stdout.splitlines(), [expected])
                    self.assertEqual(path.read_bytes(), b'abcde')

    def test_short_reads_stop_at_eof_or_error(self):
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const module = readFileSync(process.argv[2]);
const bounded = process.argv[3] === "bounded";
for (const terminal of [0, -1]) {
    const sizes = [], positions = [];
    let closed = 0, output = '';
    const files = {
        openPath() { return 73; },
        readAt(handle, into, at) {
            assert.equal(handle, 73);
            positions.push([Number(at), into.length]);
            if (at >= 5n) return terminal;
            into[0] = 97 + Number(at);
            return 1;
        },
        read(handle, into) {
            assert.equal(handle, 73);
            assert.ok(sizes.length < (bounded && terminal === 0 ? 7 : 6));
            sizes.push(into.length);
            if (sizes.length >= 6) return terminal;
            into[0] = 96 + sizes.length;
            return 1;
        },
        close(handle) { assert.equal(handle, 73); closed++; return 0; },
    };
    const instance = await instantiate(module, text => { output += text; }, {files});
    assert.equal(instance.exports.uni_run(), 0);
    const partial = bounded && terminal === 0;
    assert.deepEqual(positions, bounded ? [] : [[2,3], [3,2], [4,1], [4,3], [5,2]]);
    assert.deepEqual(sizes, partial ? [3, 2, 1, 3, 2, 1, 5] : [3, 2, 1, 3, 2, 1]);
    assert.equal(output.trim(), partial ? '2' : 'Error.ReadFailed');
    assert.equal(closed, 1);
}
"""
        for mode, fixture in (('exact', self.exact), ('bounded', self.bounded)):
            for backend in ('clang', 'direct'):
                with self.subTest(backend=backend, mode=mode), tempfile.TemporaryDirectory() as folder:
                    subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'wasm', '--wasm-backend', backend,
                                    '-o', folder, fixture], check=True, capture_output=True, timeout=300)
                    subprocess.run(['node', '--input-type=module', '-e', script, (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(),
                                    Path(folder) / 'module.wasm', mode], check=True, timeout=30)


@unittest.skipUnless(sys.platform == 'linux', 'needs /dev/full and /proc/self/mem')
class FileErrorTests(unittest.TestCase):
    def test_every_backend_names_the_same_cause(self):
        # Root passes every permission check, so those lines prove nothing there.
        shown = lambda lines: [line for line in lines if os.geteuid() or 'denied' not in line]
        stdin = {b'42': 'number: 42', b'': 'number: Failure.EmptyInput', b'4x': 'number: not a number', b'1' * 100: 'number: too long'}
        outputs = []
        for backend, (text, last) in zip(BACKENDS, stdin.items(), strict=True):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                build_tree(Path(folder))
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     cwd=folder, input=text, capture_output=True, timeout=300)
                (Path(folder) / 'closed').chmod(0o700)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                lines = run.stdout.decode().splitlines()
                self.assertEqual(shown(causes('\n'.join(lines))), shown([*EXPECTED, last]))
                outputs.append(shown(lines[:-1]))
        self.assertTrue(all(output == outputs[0] for output in outputs))

    def test_a_host_without_create_says_so(self):
        source = '''import "core:host" as core_host
import "core:dir"
import "core:fs"
import "core:path"
error Failure { include fs.Error, include path.Error }
fn main(host: core_host.Host) -> Failure!void {
    mut space = system_allocator()
    let at = try path.parse(mut space, "x")
    let file = try dir.create_new(host.files, at)
    try fs.close(move file)
}
'''
        script = ("import {readFile} from 'node:fs/promises';"
                  "const [runtime, wasm] = process.argv.slice(1);"
                  "const {instantiate} = await import(runtime);"
                  "const files = {openBeneath() { process.stdout.write('opened'); return 0; }, close() { return 0; }};"
                  "const instance = await instantiate(await readFile(wasm), t => process.stdout.write(t), {files});"
                  "process.exitCode = instance.exports.uni_run();")
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                program = Path(folder) / 'new.crk'
                program.write_text(source)
                subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'wasm', '--wasm-backend', backend,
                                '-o', folder, program], check=True, capture_output=True, timeout=300)
                run = subprocess.run(['node', '--input-type=module', '-e', script, (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(),
                                      str(Path(folder) / 'module.wasm')], capture_output=True, timeout=300)
                self.assertEqual((run.returncode, run.stdout), (1, b'the host gives the program no file access\n'), run.stderr.decode())

    def test_callers_in_the_tree_check(self):
        for path in CLEAN:
            with self.subTest(path=path.name):
                self.assertEqual(compile_path(path)[2], [])


if __name__ == '__main__':
    unittest.main()
