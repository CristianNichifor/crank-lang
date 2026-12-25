"""dir.open_entry and dir.open_entry_dir: whatever a listing names can be opened, and nothing else."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.native_build import host_target  # noqa: E402
from tests.test_dir_capabilities import build_tree, portable_tree  # noqa: E402
from tests.test_wasi_files import missing_listing, wasi_command  # noqa: E402

FIXTURE = ROOT / 'tests/fixtures/dir-entry.crk'
BUILDS = {'native': (), 'wasm': ('--target', 'wasm'), 'direct-wasm': ('--target', 'wasm', '--wasm-backend', 'direct'),
          'wasi': ('--target', 'wasm', '--wasi'), 'direct-wasi': ('--target', 'wasm', '--wasi', '--wasm-backend', 'direct')}
# Node needs the addon for folders there (SPEC.md, "Directories").
NODE_OPENS_FOLDERS = sys.platform not in ('darwin', 'win32') or bool(os.environ.get('CRANK_NODE_DIR_ADDON'))
FILE, LINK = 'Error.NotDirectory\n', 'Error.SymbolicLink\nError.SymbolicLink\n'


class DirEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folders = {}
        for name, options in BUILDS.items():
            out = cls.folders[name] = Path(scratch.name) / name
            options = options or ('--target', 'native')
            built = subprocess.run([sys.executable, ROOT / 'crank', 'build', FIXTURE, '-o', out, *options], capture_output=True, timeout=600)
            assert built.returncode == 0, built.stderr.decode()

    def commands(self, root, *arguments):
        """(name, command) for the interpreter, the native program and up to four Wasm modules."""
        yield 'interpreter', [sys.executable, ROOT / 'crank', 'run', '--steps', '100000000', FIXTURE, '--', *arguments]
        yield 'native', [self.folders['native'] / host_target().program_name, *arguments]
        for name in ('wasm', 'direct-wasm') if NODE_OPENS_FOLDERS else ():
            yield name, ['node', ROOT / 'runtime/js/wasm-call.mjs', self.folders[name], '__run', *arguments]
        for name in ('wasi', 'direct-wasi'):
            command = wasi_command(self.folders[name] / 'module.wasm', arguments, folder=root)
            if not missing_listing(command): yield name, command

    def run_in(self, root, command):
        run = subprocess.run([*map(str, command)], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        return run.stdout.replace(b'\r\n', b'\n')

    def tree(self, make):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return make(folder.name)

    def test_every_entry_opens_as_what_it_is(self):
        root = self.tree(portable_tree)
        expected = (f'0 1\n\n{FILE}0 5\nError.IsDirectory\n0 9\nplain\n\n{FILE}0 3\nError.IsDirectory\n'
                    f'1 5\nError.IsDirectory\n2 8\ndeep\n\n{FILE}')
        for name, command in self.commands(root):
            with self.subTest(name): self.assertEqual(self.run_in(root, command).decode(), expected)

    @unittest.skipIf(os.name == 'nt', 'needs names that Windows does not have, links and a FIFO')
    def test_names_that_no_path_can_spell(self):
        root = self.tree(build_tree)
        (root / 'a:b').write_text('colon')
        (root / 'c\\d').write_text('backslash')
        (root / 'e\tf\ng').write_text('control')
        (root / 'sub/x:y').mkdir()
        (root / 'sub/x:y/z\\').write_text('beneath')
        expected = (f'0 1\n\n{FILE}0 3\ncolon\n{FILE}0 3\nbackslash\n{FILE}0 5\ncontrol\n{FILE}0 5\nError.IsDirectory\n'
                    f'0 3\n{LINK}0 9\nplain\n\n{FILE}0 6\n{LINK}0 3\nError.IsDirectory\n'
                    f'1 5\nError.IsDirectory\n2 8\ndeep\n\n{FILE}1 2\n{LINK}1 3\nError.IsDirectory\n2 2\nbeneath\n{FILE}'
                    f'0 2\n{LINK}0 5\nError.NotRegularFile\n{FILE}')
        for name, command in self.commands(root):
            with self.subTest(name): self.assertEqual(self.run_in(root, command).decode(), expected)

    @unittest.skipUnless(sys.platform == 'linux', 'needs a file system that takes any bytes as a name')
    def test_a_name_that_is_not_text(self):
        root = self.tree(lambda folder: Path(folder))
        (root / os.fsdecode(b'\xff\xfe')).write_text('bytes')
        for name, command in self.commands(root):
            if 'wasi' in name: continue  # Wasmtime fails the whole listing (SPEC.md, "Files under --wasi").
            with self.subTest(name): self.assertEqual(self.run_in(root, command).decode(), f'0 2\nbytes\n{FILE}')

    @unittest.skipUnless(sys.platform == 'linux', 'needs renameat2')
    def test_an_entry_that_becomes_a_link_leads_nowhere(self):
        from tests.test_dir_changes import SWAP
        root = self.tree(build_tree)
        outside = root.parent / 'outside'
        (outside / 'x').write_text('outside')
        (root / 'sub-link').symlink_to('../outside')
        (root / 'sub/x').write_text('mine')
        (root / 'inner').mkdir()
        (root / 'inner/x').write_text('mine')
        (root / 'inner/x-link').symlink_to('../../outside/x')
        with subprocess.Popen([sys.executable, '-c', SWAP], cwd=root, stdout=subprocess.PIPE) as swap:
            try:
                swap.stdout.readline()
                for name, command in self.commands(root, 'again'):
                    if 'wasi' in name and command[0] == 'node': continue  # node:wasi opens a directory again by its path.
                    with self.subTest(name):
                        answers = self.run_in(root, command).splitlines()
                        self.assertNotIn(b'outside', answers)
                        self.assertNotIn(b'secret', answers)
                        # Both sides of the race were met.
                        self.assertGreater(answers.count(b'mine'), 0)
                        self.assertGreater(answers.count(b'Error.SymbolicLink'), 0)
            finally: swap.kill()


if __name__ == '__main__':
    unittest.main()
