"""crank fix permissions writes the table a program needs and never edits one."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]


class FixPermissionsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def fix(self, *arguments, status=0):
        done = subprocess.run([sys.executable, ROOT / 'crank', 'fix', 'permissions', *arguments], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def compiles(self, entry):
        _, checker, diagnostics, _ = compile_path(entry)
        self.assertEqual([d.message for d in diagnostics], [])
        self.assertIsNotNone(checker.permissions)
        lower(checker)

    def test_the_applications(self):
        for name, expected in (('log_summary', ['files', 'anywhere', 'input', 'output', 'args']), ('graph_analyzer', ['input', 'output']),
                               ('config_check', ['files', 'anywhere', 'input', 'output', 'args'])):
            with self.subTest(name=name):
                shutil.copytree(ROOT / 'applications' / name, self.root / name)
                entry, config = self.root / name / 'main.crk', self.root / name / 'crank.toml'
                if name == 'config_check':
                    self.assertEqual(tomllib.loads(config.read_text())['permissions'], {'project': expected})
                    self.compiles(entry)
                    config.unlink()  # Repeat generation on the temporary copy.
                self.assertIn('to write', self.fix(entry, '--check', status=1))
                self.assertIn('+[permissions]', self.fix(entry, '--diff'))
                self.assertFalse(config.exists())
                self.fix(entry)
                written = config.read_bytes()
                self.assertEqual(tomllib.loads(written.decode())['permissions'], {'project': expected})
                self.compiles(entry)
                self.assertIn('unchanged', self.fix(entry))
                self.fix(entry, '--check')
                self.assertEqual(config.read_bytes(), written)

    def test_libraries_and_several_programs_share_one_table(self):
        for name in ('lib', 'idle'): (self.root / name).mkdir()
        (self.root / 'lib/lib.crk').write_text('pub fn act() { print(1) }\npub fn quiet() {}\n')
        config = self.root / 'crank.toml'
        head = '# kept\n[collections]\nlib = "lib"\nidle = "idle"'
        config.write_text(head)
        one, two = self.root / 'one.crk', self.root / 'two.crk'
        one.write_text('import "lib:lib"\nfn main() { lib.quiet() }\n')
        two.write_text('import "lib:lib"\nfn main() { lib.act() }\n')
        from crank_lang.frontend.lockfile import lock_command
        self.assertEqual(lock_command(self.root, out=lambda line: None), 0)  # a program reads lib only under a crank.lock (E802)
        self.fix(one, two)
        self.assertTrue(config.read_text().startswith(head + '\n\n'))
        self.assertEqual(tomllib.loads(config.read_text())['permissions'], {'project': ['output'], 'lib': ['output'], 'idle': []})
        self.compiles(one)
        self.compiles(two)

    def test_what_it_refuses_stays_unchanged(self):
        entry, config = self.root / 'main.crk', self.root / 'crank.toml'
        entry.write_text('fn main() { print(1) }\n')
        for text in ('[permissions]\nproject = ["nope"]\n', '[collections\n'):
            with self.subTest(text=text):
                config.write_text(text)
                self.assertIn('E414', self.fix(entry, status=2))
                self.assertEqual(config.read_text(), text)
        config.write_text('[permissions]\n')  # a table that refuses the program is still the owner's
        self.assertIn('unchanged', self.fix(entry))
        self.assertEqual(config.read_text(), '[permissions]\n')
        config.unlink()
        entry.write_text('fn main() { prin(1) }\n')
        self.assertIn('does not compile', self.fix(entry, status=2))
        self.assertFalse(config.exists())
        self.assertIn('entry file', self.fix(status=1))
        self.assertIn('not a file', self.fix(self.root, status=1))


if __name__ == '__main__':
    unittest.main()
