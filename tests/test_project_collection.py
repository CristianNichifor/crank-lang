"""The implicit project: collection root (docs/reference/collections.md, Named roots)."""
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend import modules
from crank_lang.backends.c.backend import CBackend

LIBRARY = 'pub fn seven() -> i32 { return 7 }\n'
NESTED = 'import "project:lib/numbers"\npub fn eight() -> i32 { return numbers.seven() + 1 }\n'
MAIN = ('import "project:lib/numbers"\nimport "project:lib/deep/more"\n'
        'fn main() -> i32 { return numbers.seven() + more.eight() }\n')


class ProjectCollectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def fault(self, entry):
        with self.assertRaises(Fault) as raised:
            modules.ModuleLoader().discover(entry)
        return raised.exception.diagnostic

    def test_root_is_the_directory_of_crank_toml(self):
        self.write('app/crank.toml', '')
        self.write('app/lib/numbers.crk', LIBRARY)
        self.write('app/lib/deep/more.crk', NESTED)
        entry = self.write('app/src/cli/main.crk', MAIN)
        self.assertEqual(modules.named_collections(entry), {'project': self.root / 'app'})
        CBackend(checked(entry)).generate()

    def test_root_is_the_entry_directory_without_crank_toml(self):
        self.write('lib/numbers.crk', LIBRARY)
        self.write('lib/deep/more.crk', NESTED)
        entry = self.write('main.crk', MAIN)
        self.assertEqual(modules.named_collections(entry), {'project': self.root})
        CBackend(checked(entry)).generate()

    def test_missing_project_module_is_e202(self):
        entry = self.write('main.crk', 'import "project:absent"\nfn main() -> i32 { return 0 }\n')
        self.assertEqual(self.fault(entry).code, 'E202')

    def test_project_cannot_be_rebound(self):
        self.write('other/x.crk', LIBRARY)
        self.write('crank.toml', '[collections]\nproject = "other"\n')
        entry = self.write('main.crk', 'import "project:x"\nfn main() -> i32 { return x.seven() }\n')
        diagnostic = self.fault(entry)
        self.assertEqual(diagnostic.code, 'E296')
        self.assertIn('project is built in', diagnostic.message)

    def test_a_named_root_may_share_the_project_directory(self):
        self.write('crank.toml', '[collections]\nhere = "."\n')
        self.write('lib/numbers.crk', LIBRARY)
        entry = self.write('main.crk', 'import "here:lib/numbers"\nfn main() -> i32 { return numbers.seven() }\n')
        self.assertEqual(modules.named_collections(entry), {'here': self.root, 'project': self.root})
        CBackend(checked(entry)).generate()


if __name__ == '__main__':
    unittest.main()
