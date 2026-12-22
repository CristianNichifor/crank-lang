"""Cross-root module cycles in ordinary, incremental and workspace discovery."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental.resolver_freshness import capture_resolution


CRANK = Path(__file__).resolve().parents[1] / 'crank'


class CollectionCycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.app = self.root / 'app'
        self.entry = self.app / 'main.crk'
        for directory in ('app', 'alpha/src', 'beta/src'):
            (self.root / directory).mkdir(parents=True)
        (self.app / 'crank.toml').write_text(
            '[collections]\nalpha = "../alpha"\nbeta = "../beta"\n')
        self.entry.write_text('import "alpha:src/lib"\nfn main() { print(lib.answer()) }\n')
        self.a = self.root / 'alpha/src/lib.crk'
        self.b = self.root / 'beta/src/lib.crk'
        self.a.write_text('import "beta:src/lib" as b\npub fn answer() -> i32 { return b.value() }\n')
        self.b.write_text('import "alpha:src/lib" as a\npub fn value() -> i32 { return a.answer() }\n')

    def check_cycle(self, message):
        for discover in (ModuleLoader().discover, capture_resolution):
            with self.subTest(discover=discover):
                with self.assertRaises(Fault) as failed:
                    discover(self.entry)
                diagnostic = failed.exception.diagnostic
                self.assertEqual(diagnostic.code, 'E201')
                self.assertEqual(diagnostic.message, message)
                self.assertEqual(Path(diagnostic.token.file), self.b)
                self.assertEqual(diagnostic.token.line, 1)

    def test_equal_basenames_across_named_collections(self):
        self.check_cycle('Import cycle: alpha/src/lib.crk -> beta/src/lib.crk -> alpha/src/lib.crk')

    def test_project_import_back_to_entry(self):
        self.b.write_text('import "project:main"\npub fn value() -> i32 { return 7 }\n')
        self.check_cycle('Import cycle: main.crk -> alpha/src/lib.crk -> beta/src/lib.crk -> main.crk')

    def cli(self, cwd, *args, status=0):
        proc = subprocess.run([sys.executable, CRANK, *args], cwd=cwd,
                              capture_output=True, text=True, timeout=60)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, status, output)
        return output if status else proc.stdout

    def test_workspace_rejects_member_cycle_and_accepts_repaired_diamond(self):
        (self.root / 'crank.toml').write_text('[workspace]\nmembers = ["app", "beta"]\n')
        (self.root / 'beta/crank.toml').write_text('[package]\nname = "beta"\n')
        (self.root / 'beta/main.crk').write_text('fn main() {}\n')
        self.cli(self.app, 'lock')
        output = self.cli(self.root, 'workspace', 'check', status=1)
        self.assertIn('E201', output)
        self.assertIn('alpha/src/lib.crk -> beta/src/lib.crk -> alpha/src/lib.crk', output)
        self.b.write_text('pub fn value() -> i32 { return 7 }\n')
        self.entry.write_text('import "alpha:src/lib" as a\nimport "beta:src/lib" as b\n'
                              'fn main() { print(a.answer() + b.value()) }\n')
        self.cli(self.app, 'lock')
        self.cli(self.root, 'workspace', 'check')
        self.assertEqual(self.cli(self.app, 'run').strip(), '14')
