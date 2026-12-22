"""Directory capabilities: listing agreement and escape attempts on every backend."""
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.interpreter import os_dirs
from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault

ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
FIXTURE = ROOT / 'tests/fixtures/host-dir.crk'
WALK = ROOT / 'tests/fixtures/dir-walk.crk'
REJECTED = {'host-dir-forged': 'E141', 'host-dir-open-direct': 'E204', 'host-dir-raw-path': 'E400',
            'host-dir-closed-twice': 'E160', 'host-dir-not-closed': 'E331',
            'host-dir-typed-try-leaks': 'E331', 'path-forged': 'E401'}


TIMEOUT = 60


def crank(*arguments, cwd=None):
    """Run crank in its own process group, so a program that hangs on a FIFO
    is stopped with it; otherwise it would hold the output pipes open."""
    command = [sys.executable, ROOT / 'crank', *arguments]
    if os.name == 'nt':
        return subprocess.run(command, cwd=cwd, capture_output=True, timeout=TIMEOUT)
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        try:
            out, err = process.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            raise
    return subprocess.CompletedProcess(command, process.returncode, out, err)


def portable_tree(folder):
    """A directory and a secret outside it, with identical bytes on each host."""
    outside, root = Path(folder) / 'outside', Path(folder) / 'root'
    (root / 'sub/inner').mkdir(parents=True)
    (root / 'empty').mkdir()
    outside.mkdir()
    (outside / 'secret').write_bytes(b'secret\n')
    (root / 'plain.txt').write_bytes(b'plain\n')
    (root / 'sub/inner/deep.txt').write_bytes(b'deep\n')
    (root / 'a').touch()
    return root


def build_tree(folder):
    root = portable_tree(folder)
    outside = root.parent / 'outside'
    (root / 'out').symlink_to(outside)
    (root / 'up').symlink_to('..')
    (root / 'sub/up').symlink_to('../../outside')
    (root / 'secret').symlink_to(outside / 'secret')
    os.mkfifo(root / 'zpipe')
    # A name path.parse refuses is still listed; a prefix sorts first.
    (root / 'a:b').write_text('')
    return root


EXPECTED = b"""file 1 97 97
file 3 97 98
directory 5 101 121
link 3 111 116
file 9 112 116
link 6 115 116
directory 3 115 98
link 2 117 112
other 5 122 101
done
"""


class DirCapabilityTests(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'needs a POSIX FIFO and colon in a file name')
    def test_listing_and_escapes_agree_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                run = crank('run', '--backend', backend, FIXTURE, cwd=build_tree(folder))
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                self.assertEqual(run.stdout, EXPECTED)

    def test_walk_hidden_files_and_nested_directories(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = portable_tree(folder)
                (root / '.first').touch()
                (root / 'sub/.hidden').mkdir()
                (root / 'sub/.hidden/file').touch()
                run = crank('run', '--backend', backend, WALK, cwd=root)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                self.assertEqual(run.stdout, b'a\nplain.txt\nsub/inner/deep.txt\nend\n'
                                 b'.first\na\nplain.txt\nsub/.hidden/file\nsub/inner/deep.txt\nend\n')

    @unittest.skipIf(os.name == 'nt', 'needs POSIX permission bits and colon in a file name')
    @unittest.skipIf(os.name != 'nt' and os.geteuid() == 0, 'root can list every directory')
    def test_a_walk_agrees_on_all_backends(self):
        skipped = ('a', 'a:b', 'plain.txt', 'closed: permission denied', 'odd:name: invalid path', 'sub/z.txt',
                   'sub/inner/deep.txt', 'end')
        visited = ('.first', *skipped[:3], '.git/config', *skipped[3:-1], 'sub/inner/.rc/x', 'end')
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = build_tree(folder)
                for name in ('.git', 'odd:name', 'closed', 'sub/inner/.rc'): (root / name).mkdir()
                for name in ('.git/config', '.first', 'odd:name/x', 'closed/x', 'sub/z.txt', 'sub/inner/.rc/x'): (root / name).touch()
                (root / 'closed').chmod(0)
                self.addCleanup(lambda at=root / 'closed': at.exists() and at.chmod(0o700))
                run = crank('run', '--backend', backend, WALK, cwd=root)
                (root / 'closed').chmod(0o700)
                self.assertEqual((run.returncode, run.stdout.decode()), (0, ''.join(f'{line}\n' for line in skipped + visited)),
                                 run.stderr.decode())

    def test_hosts_refuse_an_unparsed_path(self):
        # The guest only sends parsed paths; each host still checks the names.
        with tempfile.TemporaryDirectory() as folder:
            root = os_dirs.open_path(os.fsencode(portable_tree(folder)), True)
            self.assertGreaterEqual(root, 0)
            try:
                for path in (b'..', b'sub/../plain.txt', b'/etc/passwd', b'', b'./plain.txt', b'plain.txt\0'):
                    self.assertEqual(os_dirs.open_beneath(root, path, False), os_dirs.INVALID_PATH, path)
            finally:
                os.close(root)
            script = ("const {nodeFiles} = await import(process.argv[1]);"
                      "const root = nodeFiles.openBeneath(-1, new Uint8Array(), true);"
                      "console.log(['..', 'sub/../plain.txt', '/etc/passwd', '', './plain.txt', 'plain.txt\\0', 'plain.txt']"
                      ".map(p => Math.sign(nodeFiles.openBeneath(root, Buffer.from(p), false))).join(' '));")
            run = subprocess.run(['node', '--input-type=module', '-e', script, (ROOT / 'runtime/js/wasm-node-files.mjs').as_uri()],
                                 cwd=Path(folder) / 'root', capture_output=True, timeout=60)
            self.assertEqual(run.stdout, b'-1 -1 -1 -1 -1 -1 1\n', run.stderr.decode())

    def test_listing_lands_in_the_callers_arena(self):
        source = '''import "core:host" as core_host
import "core:dir"
import "core:fs"
import "base:mem"

error Error { include fs.Error, include mem.ArenaError }

fn main(host: core_host.Host) -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 4096)
    let root = try dir.open_path(host.anywhere, ".")
    defer dir.discard(move root)
    let before = arena_remaining(mut space)
    let list = try dir.entries(root, mut space)
    print(dir.count(list), before > arena_remaining(mut space))
    mut small = try arena(mut heap, 32)
    let missed = dir.entries(root, mut small)
    let none = try move missed
    return
}
'''
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                tree = portable_tree(folder) if os.name == 'nt' else build_tree(folder)
                program = Path(folder) / 'arena.crk'
                program.write_text(source)
                run = crank('run', '--backend', backend, program, cwd=tree)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                count = b'4' if os.name == 'nt' else b'9'
                self.assertEqual(run.stdout, count + b' true\nallocation failed\n')

    def test_wasm_host_without_directories_reports_unavailable(self):
        script = ("import {readFile} from 'node:fs/promises';"
                  "const [runtime, wasm] = process.argv.slice(1);"
                  "const {instantiate} = await import(runtime);"
                  "const instance = await instantiate(await readFile(wasm), t => process.stdout.write(t), {});"
                  "process.exitCode = instance.exports.uni_run();")
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                built = crank('build', '--target', 'wasm', '--wasm-backend', backend, '-o', folder, FIXTURE)
                self.assertEqual(built.returncode, 0, built.stderr.decode())
                run = subprocess.run(['node', '--input-type=module', '-e', script, (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(),
                                      str(Path(folder) / 'module.wasm')], capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, b'the host gives the program no file access\n')

    def test_wasm_host_with_path_access_but_no_listing_reports_unavailable(self):
        # An explicitly opened directory reaches dir_list without first using
        # descriptor-relative dir_open. Exercise the Node adapter and custom
        # hosts that omit listing, report a failure, or become unavailable
        # between sizing the listing and reading it.
        script = """
            import {readFile} from 'node:fs/promises';
            const [runtime, adapter, wasm, mode] = process.argv.slice(1);
            const windows = process.platform === 'win32';
            delete process.env.CRANK_NODE_DIR_ADDON;
            Object.defineProperty(process, 'platform', {value: 'darwin'});
            const {instantiate} = await import(runtime);
            const {nodeFiles} = await import(adapter);
            const files = {...nodeFiles};
            // Simulate an already-open directory on Windows where Node's
            // openSync cannot open one without the native adapter.
            if (windows) {
                files.openPath = () => 99;
                files.close = () => 0;
            }
            if (mode === 'missing') delete files.list;
            if (mode === 'failure') files.list = () => null;
            if (mode === 'denied') files.list = () => -5;
            if (mode === 'late-unavailable') {
                let calls = 0;
                files.list = () => ++calls === 1 ? new Uint8Array(0) : -2;
            }
            const instance = await instantiate(await readFile(wasm),
                t => process.stdout.write(t), {files});
            process.exitCode = instance.exports.uni_run();
        """
        unavailable = b'the host gives the program no file access\n'
        for backend in ('clang', 'direct'):
            with tempfile.TemporaryDirectory() as folder:
                built = crank('build', '--target', 'wasm', '--wasm-backend', backend, '-o', folder, FIXTURE)
                self.assertEqual(built.returncode, 0, built.stderr.decode())
                for mode, expected in (('node', unavailable), ('missing', unavailable),
                                       ('failure', b'input read failed\n'),
                                       ('denied', b'permission denied\n'), ('late-unavailable', unavailable)):
                    with self.subTest(backend=backend, mode=mode):
                        run = subprocess.run(['node', '--input-type=module', '-e', script,
                                              (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(),
                                              (ROOT / 'runtime/js/wasm-node-files.mjs').as_uri(),
                                              str(Path(folder) / 'module.wasm'), mode],
                                             cwd=folder, capture_output=True, timeout=60)
                        self.assertEqual(run.returncode, 1, run.stderr.decode())
                        self.assertEqual(run.stdout, expected)

    def test_forging_and_raw_paths_are_rejected(self):
        for name, code in REJECTED.items():
            with self.subTest(name=name):
                with self.assertRaises(Fault) as caught:
                    checked(ROOT / 'tests/reject' / f'{name}.crk')
                self.assertEqual(caught.exception.diagnostic.code, code)


if __name__ == '__main__':
    unittest.main()
