"""Writing beneath a DirectoryAccess and opening what a host path names: one answer on every backend."""
import os
from pathlib import Path
import resource
import signal
import stat
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.tooling.child_process import no_core_dump
from tests.test_dir_capabilities import BACKENDS, build_tree, crank
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/wasi-files.crk'
LONG = 'a' * 300

# Requests (the fixture explains the letters) in order, each with its answer.
CHANGES = (
    ('cmade', 'new'), ('cplain.txt', 'new'), ('csub/made', 'new'), ('nfresh', 'new'), ('nfresh', 'AlreadyExists'),
    ('pplain.txt', 'next'), ('pnone', 'next'), ('psub/inner/deep.txt', 'next'), ('pmissing/x', 'NotFound'), ('psub', 'IsDirectory'),
    ('kone', ''), ('kone', 'AlreadyExists'), ('kmissing/x', 'NotFound'), ('kone/two', ''), ('zone', 'NotEmpty'), ('zone/two', ''), ('zone', ''),
    ('zone', 'NotFound'), ('zplain.txt', 'NotDirectory'), ('xsub', 'IsDirectory'), ('xmissing', 'NotFound'), ('xfresh', ''), ('ffresh', 'NotFound'),
    ('mmade>moved', ''), ('fmade', 'NotFound'), ('fmoved', 'new'), ('mmoved>sub/inner/deep.txt', ''), ('fsub/inner/deep.txt', 'new'),
    ('mmissing>x', 'NotFound'), ('mplain.txt>missing/x', 'NotFound'), ('mplain.txt>sub', 'IsDirectory'), ('msub>plain.txt', 'NotDirectory'),
    ('mempty>sub', 'NotEmpty'), ('msub>sub/inner/x', 'RenameFailed'),
    # No link is followed, on the way or at the end; a change of names acts on the link itself.
    ('cout/x', 'SymbolicLink'), ('csecret', 'SymbolicLink'), ('nsecret', 'AlreadyExists'), ('kout/x', 'SymbolicLink'), ('kout', 'AlreadyExists'),
    ('xout/secret', 'SymbolicLink'), ('zout', 'NotDirectory'), ('mout/secret>x', 'SymbolicLink'), ('mplain.txt>out/x', 'SymbolicLink'),
    ('psub/up/secret', 'SymbolicLink'), ('psecret', 'SymbolicLink'), ('pzpipe', 'NotRegularFile'), ('xup', ''), ('fup', 'NotFound'), ('mout>away', ''), ('laway', 'SymbolicLink'),
    ('czpipe', 'NotRegularFile'), ('csub', 'IsDirectory'), ('cplain.txt/x', 'NotDirectory'), ('c' + LONG, 'InvalidPath'),
    ('arow', 'more'), ('arow', 'more\nmore'), ('trow', 'mre\no.'), ('tsub', 'IsDirectory'), ('asub', 'IsDirectory'), ('aplain', 'more'),
    ('aaway/x', 'SymbolicLink'), ('asecret', 'SymbolicLink'), ('amissing/x', 'NotFound'), ('azpipe', 'NotRegularFile'),
    ('c../x', 'PathEscapes'), ('x/etc/hosts', 'PathEscapes'), ('mplain.txt>../x', 'PathEscapes'), ('s', ''),
)
# What a path of the host reaches: anything, links and ".." included.
ANYWHERE = (
    ('r../outside/secret', 'secret'), ('rsub/up/secret', 'secret'), ('rsecret', 'secret'), ('r./sub//inner/deep.txt', 'deep'),
    ('osub/inner', 'fdeep.txt'), ('o../outside', 'fsecret'), ('oout', 'fsecret'), ('oempty', ''), ('o.', None),
    ('r', 'NotFound'), ('r.', 'IsDirectory'), ('o', 'NotFound'), ('oplain.txt', 'NotDirectory'), ('rmissing', 'NotFound'), ('r' + LONG, 'InvalidPath'),
)


def shown(answers):
    return ''.join(f'Failure.{text}\n' if text[:1].isupper() else text + ('\n\n' if text else '\n') for _, text in answers)


class DirChangeBase(unittest.TestCase):
    def tree(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return build_tree(folder.name)


class DirChangeTests(DirChangeBase):
    def run_requests(self, backend, root, answers):
        run = crank('run', '--backend', backend, FIXTURE, '--', *(request for request, _ in answers), cwd=root)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        wanted = [shown([answer]) for answer in answers]
        self.assertEqual(run.stdout.decode(), ''.join(wanted))

    def test_changes_agree_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                root = self.tree()
                self.run_requests(backend, root, CHANGES)
                self.assertEqual([path.name for path in (root.parent / 'outside').iterdir()], ['secret'])
                self.assertEqual((root.parent / 'outside/secret').read_text(), 'secret\n')
                self.assertTrue((root / 'secret').is_symlink())
                self.assertEqual(list(root.rglob('.crank-*')), [])
                umask = os.umask(0)
                os.umask(umask)
                self.assertEqual(stat.S_IMODE((root / 'plain.txt').stat().st_mode), 0o666 & ~umask)

    def test_tasks_keep_file_effects_in_spawn_order(self):
        fixture = ROOT / 'tests/fixtures/task-file-order.crk'
        expected = b'A' * 128 + b'B' * 64 + b'C' * 32 + b'D' * 64 + b'E' * 16

        def prepare(root):
            (root / 'original').write_bytes(b'')
            os.link(root / 'original', root / 'alias')

        def verify(root, run):
            self.assertEqual((run.returncode, run.stdout), (0, b'size 224\ninline size 288\n'), run.stderr.decode())
            self.assertEqual((root / 'left').read_bytes(), b'L' * 64)
            self.assertEqual((root / 'right').read_bytes(), b'R' * 64)
            self.assertEqual((root / 'original').read_bytes(), expected)
            self.assertEqual((root / 'alias').read_bytes(), expected)

        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                prepare(root)
                verify(root, crank('run', '--backend', backend, fixture, cwd=root))

        with tempfile.TemporaryDirectory() as folder:
            build = Path(folder) / 'threaded'
            built = crank('build', fixture, '-o', build, '--target', 'native', '--threads', '4')
            self.assertEqual(built.returncode, 0, built.stderr.decode())
            for round in range(10):
                with self.subTest(backend='threaded native', round=round):
                    root = Path(folder) / str(round)
                    root.mkdir()
                    prepare(root)
                    run = subprocess.run([build / 'program'], cwd=root, capture_output=True, timeout=60)
                    verify(root, run)

    def test_a_host_path_reaches_anything(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                root = self.tree()
                absolute = (('r' + str(root.parent / 'outside/secret'), 'secret'), ('o' + str(root / 'sub/inner'), 'fdeep.txt'))
                self.run_requests(backend, root, (*(answer for answer in ANYWHERE if answer[1] is not None), *absolute))

    def test_replace_leaves_other_spare_files_alone(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                root = self.tree()
                (root / '.crank-000.tmp').write_text('of another writer')
                (root / '.crank-001.tmp').symlink_to('../outside/secret')
                self.run_requests(backend, root, (('pplain.txt', 'next'),))
                self.assertEqual((root / '.crank-000.tmp').read_text(), 'of another writer')
                self.assertEqual((root.parent / 'outside/secret').read_text(), 'secret\n')
                self.assertFalse((root / '.crank-002.tmp').exists())


SWAP = '''import ctypes, os, sys
# Exchange sub with a link to ../outside, and x beneath it with one to ../../outside/x, until stopped.
libc = ctypes.CDLL(None, use_errno=True)
print('ready', flush=True)
while True:
    for a, b in ((b'sub', b'sub-link'), (b'inner/x', b'inner/x-link')):
        libc.renameat2(-100, a, -100, b, 2)
'''


def race(case, command, rounds):
    """Run command(requests) in a tree whose names become links and back all the time: what is outside stays as it was."""
    root = case.tree()
    outside = root.parent / 'outside'
    for name in ('x', 'y', 'deep.txt'): (outside / name).write_text('outside')
    (outside / 'd').mkdir()
    (root / 'sub-link').symlink_to('../outside')
    (root / 'inner').mkdir()
    (root / 'inner/x').write_text('mine')
    (root / 'inner/x-link').symlink_to('../../outside/x')
    before = {path.name: path.is_dir() or (path.read_bytes(), path.stat().st_ino) for path in outside.iterdir()}
    requests = ['csub/x', 'nsub/y', 'psub/x', 'msub/x>sub/z', 'mplain.txt>sub/y', 'cplain.txt', 'xsub/y', 'ksub/d', 'zsub/d', 'fsub/x', 'lsub',
                'cinner/x', 'asub/x', 'ainner/x', 'pinner/x', 'ninner/x', 'finner/x', 'xsub/x'] * 10
    with subprocess.Popen([sys.executable, '-c', SWAP], cwd=root, stdout=subprocess.PIPE) as swap:
        try:
            swap.stdout.readline()
            answers = {}
            for _ in range(rounds):
                run = subprocess.run(command(requests, root), cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
                case.assertEqual(run.returncode, 0, run.stderr)
                case.assertNotIn('outside', run.stdout)
                for line in run.stdout.splitlines(): answers[line] = answers.get(line, 0) + 1
        finally: swap.kill()
    after = {path.name: path.is_dir() or (path.read_bytes(), path.stat().st_ino) for path in outside.iterdir()}
    case.assertEqual(after, before)
    # Both sides of the race were met.
    case.assertGreater(answers.get('Failure.SymbolicLink', 0), 0, answers)
    case.assertGreater(answers.get('new', 0) + answers.get('next', 0), 0, answers)
    return answers


@unittest.skipUnless(sys.platform == 'linux', 'needs renameat2 and resource limits')
class HostileTests(DirChangeBase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.commands = {}
        call = ROOT / 'runtime/js/wasm-call.mjs'
        for name, *options in (('native', '--target', 'native'), ('wasm', '--target', 'wasm'), ('direct-wasm', '--target', 'wasm', '--wasm-backend', 'direct')):
            out = Path(scratch.name) / name
            built = crank('build', FIXTURE, '-o', out, *options)
            assert built.returncode == 0, built.stderr.decode()
            cls.commands[name] = [out / 'program'] if name == 'native' else ['node', call, out, '__run']

    def test_names_that_become_links_lead_nowhere(self):
        interpreted = [sys.executable, ROOT / 'crank', 'run', '--steps', '100000000', FIXTURE, '--']
        for name, command in {**self.commands, 'interpreter': interpreted}.items():
            with self.subTest(name):
                race(self, lambda requests, _, command=command: [*map(str, command), *requests], 4 if name == 'interpreter' else 10)

    def test_a_replace_that_fails_keeps_the_old_file(self):
        def limit():
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (2, 2))
        for name, command in self.commands.items():
            with self.subTest(name):
                root = self.tree()
                run = subprocess.run([*map(str, command), 'pplain.txt', 'nfresh'], cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
                                     timeout=60, restore_signals=False, preexec_fn=limit)
                self.assertEqual((run.returncode, run.stdout), (0, b'Failure.WriteFailed\n' * 2), run.stderr)
                self.assertEqual((root / 'plain.txt').read_text(), 'plain\n')
                self.assertEqual(list(root.glob('.crank-*')), [])


class ReplaceTests(HostileTests):
    """The permission bits and the new file beside the old one."""
    # Only the tests of this class.
    test_names_that_become_links_lead_nowhere = test_a_replace_that_fails_keeps_the_old_file = None

    def ways(self):
        yield 'interpreter', [sys.executable, str(ROOT / 'crank'), 'run', str(FIXTURE), '--']
        for name, command in self.commands.items(): yield name, [*map(str, command)]

    def test_a_replaced_file_keeps_its_permission_bits(self):
        umask = os.umask(0)
        os.umask(umask)
        for name, command in self.ways():
            with self.subTest(name):
                root = self.tree()
                for bits in (0o600, 0o400, 0o755, 0o666):
                    (root / f'{bits:o}').write_text('old')
                    (root / f'{bits:o}').chmod(bits)
                run = subprocess.run([*command, 'p600', 'p400', 'p755', 'p666', 'pfresh'], cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
                                     timeout=120)
                self.assertEqual((run.returncode, run.stdout), (0, b'next\n\n' * 5), run.stderr)
                modes = {path: stat.S_IMODE((root / path).stat().st_mode) for path in ('600', '400', '755', '666', 'fresh')}
                self.assertEqual(modes, {'600': 0o600, '400': 0o400, '755': 0o755, '666': 0o666, 'fresh': 0o666 & ~umask})

    def test_files_that_crashes_left_are_never_in_the_way(self):
        root = self.tree()
        program = str(self.commands['native'][0])
        for _ in range(3):
            run = subprocess.run([program, 'pplain.txt'], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                                 preexec_fn=lambda: (no_core_dump(), resource.setrlimit(resource.RLIMIT_FSIZE, (2, 2))))
            self.assertEqual(run.returncode, -signal.SIGXFSZ)
            self.assertEqual((root / 'plain.txt').read_text(), 'plain\n')
        left = sorted(path.name for path in root.glob('.crank-*'))
        self.assertEqual(len(left), 3)
        for number in range(1000): (root / f'.crank-{number:03d}.tmp').write_text('')
        for _, command in self.ways():
            run = subprocess.run([*command, 'pplain.txt'], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
            self.assertEqual((run.returncode, run.stdout), (0, b'next\n\n'), run.stderr)
        self.assertEqual(sorted(path.name for path in root.glob('.crank-????????.tmp')), left)

    def test_no_file_takes_the_place_of_a_closed_stream(self):
        source = CapabilityTests.HEAD + '''
error Failure { include fs.Error, include path.Error }
fn main(host: core_host.Host) -> Failure!void {
    mut space = system_allocator()
    let at = try path.parse(mut space, "made")
    mut file = try dir.create(host.files, at)
    defer fs.discard(move file)
    try fs.write(mut file, "data")
    let out = io.write_stream(host.stdout, "streamed")
    out catch {}
    let err = io.write_stream(host.stderr, "streamed")
    err catch {}
    try fs.write(mut file, "more")
}
'''
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'program.crk'
            program.write_text(source)
            ways = {'interpreter': [sys.executable, ROOT / 'crank', 'run', program]}
            for name, *options in (('native', '--target', 'native'), ('wasm', '--target', 'wasm')):
                built = crank('build', program, '-o', Path(folder) / name, *options)
                self.assertEqual(built.returncode, 0, built.stderr.decode())
            ways['native'] = [Path(folder) / 'native/program']
            ways['wasm'] = ['node', ROOT / 'runtime/js/wasm-call.mjs', Path(folder) / 'wasm', '__run']
            for name, command in ways.items():
                with self.subTest(name):
                    made = Path(folder) / 'made'
                    made.unlink(missing_ok=True)
                    subprocess.run(['sh', '-c', 'exec "$@" 0<&- 1>&- 2>&-', 'sh', *map(str, command)], cwd=folder, timeout=120)
                    self.assertEqual(made.read_bytes(), b'datamore')


class CapabilityTests(unittest.TestCase):
    HEAD = 'import "core:host" as core_host\nimport "core:dir"\nimport "core:fs"\nimport "core:io"\nimport "core:path"\n'

    def codes(self, text):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'program.crk'
            program.write_text(self.HEAD + text)
            try: checked(program)
            except Fault as fault: return [fault.diagnostic.code]
            return []

    def test_the_working_directory_of_host_needs_no_close(self):
        self.assertEqual(self.codes('fn main(host: core_host.Host) { print(1) }'), [])
        self.assertEqual(self.codes('fn main(host: core_host.Host) { let root = core_host.take_files(move host) print(1) }'), ['E331'])

    def test_tokens_are_not_forged(self):
        for text in ('core_host.DirectoryAccess { handle: 3, rights: 3 }', 'core_host.AnywhereAccess { rights: 3 }', 'core_host.FileAccess { handle: 3, rights: 3 }'):
            self.assertEqual(self.codes(f'fn main() {{ let x = {text} }}'), ['E141'], text)

    def test_a_directory_for_reading_gives_no_write(self):
        source = self.HEAD + '''
error Failure { include fs.Error, include path.Error, include io.Error }
fn why(outcome: fs.Error!void) { outcome catch |e| { print(error_name(e)) return } print("ok") }
// The weaker token outlives the one that it comes from.
fn narrowed(root: ref core_host.DirectoryAccess, at: ref path.Path) -> fs.Error!core_host.DirectoryAccess {
    let there = try dir.open_dir(root, at)
    defer dir.discard(move there)
    return dir.read_only(there)
}
fn main(host: core_host.Host) -> Failure!void {
    mut space = system_allocator()
    let at = try path.parse(mut space, "plain.txt")
    let sub = try path.parse(mut space, "sub")
    let all = try dir.read_only(host.files)
    defer dir.discard(move all)
    let weak = try narrowed(host.files, sub)
    defer dir.discard(move weak)
    why(dir.write_file(weak, at, "x"))
    let entries = try dir.entries(weak, mut space)
    try io.write_stream(host.stdout, "still there\\n")
    let inner = try dir.open_dir(all, sub)
    defer dir.discard(move inner)
    why(dir.write_file(all, at, "x"))
    why(dir.write_file(inner, at, "x"))
    why(dir.replace_file(all, at, "x"))
    why(dir.rename(all, at, sub))
    why(dir.delete_file(all, at))
    why(dir.create_dir(all, sub))
    why(dir.sync(all))
    let bytes = try dir.read_file(all, mut space, at)
    print(bytes.len)
}
'''
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = build_tree(folder)
                program = Path(folder) / 'program.crk'
                program.write_text(source)
                run = crank('run', '--backend', backend, program, cwd=root)
                self.assertEqual((run.returncode, run.stdout.decode()), (0, 'Error.NoWriteRight\nstill there\n' + 'Error.NoWriteRight\n' * 7 + '6\n'), run.stderr.decode())

    def test_an_error_of_another_set_comes_with_the_way_to_turn_it(self):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'program.crk'
            program.write_text(self.HEAD + '''error Failure { Other }
fn go(host: ref core_host.Host) -> Failure!void {
    let found = dir.open_path(host.anywhere, "x") catch |why| { fail why }
    dir.discard(move found)
}
fn main(host: core_host.Host) -> Failure!void { try go(host) }
''')
            with self.assertRaises(Fault) as caught: checked(program)
        found = caught.exception.diagnostic
        self.assertEqual(found.code, 'E312')
        self.assertEqual(found.hint, 'Add include fs.Error to error Failure, or fail with a variant of Failure.')

    def test_two_enums_of_one_name_show_their_modules(self):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'program.crk'
            program.write_text(self.HEAD + '''error Error { include fs.Error }
fn go(file: mut core_host.FileAccess) -> Error!void { return fs.sync(mut file) }
fn main() {}
''')
            with self.assertRaises(Fault) as caught: checked(program)
        self.assertEqual(caught.exception.diagnostic.message, 'Expected Error!void, found fs.Error!void')


if __name__ == '__main__':
    unittest.main()
