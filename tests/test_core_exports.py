"""export(core): functions importable only by the bundled core.* modules."""
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import _parse_module
from crank_lang.incremental.semantic_identity import build_module_identity


class CoreExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def write(self, relative, text):
        path = self.folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def rejected(self, path, code, fragment):
        with self.assertRaises(Fault) as caught:
            checked(path)
        self.assertEqual(caught.exception.diagnostic.code, code, caught.exception.diagnostic.message)
        self.assertIn(fragment, caught.exception.diagnostic.message)

    def test_user_modules_cannot_import_unvalidated_text_copies(self):
        for name in ('copy_valid', 'copy_valid_in'):
            with self.subTest(name=name):
                path = self.write(f'{name}.crk', f'import core.text.{{Text,{name}}}\nfn main() {{}}\n')
                self.rejected(path, 'E204', 'only to core.* modules')

    def test_local_core_directory_is_not_the_bundled_library(self):
        # A user module under a local core/ folder still resolves core.text to
        # the bundled module, and is not itself a bundled core module.
        self.write('core/forge.crk', """module core.forge
import core.text.{Text,copy_valid}
export fn forge(source: []u8) -> !Text { return copy_valid(source) }
""")
        path = self.write('main.crk', 'import core.forge.{forge}\nfn main() {}\n')
        self.rejected(path, 'E204', 'only to core.* modules')

    def test_scope_is_reserved_for_bundled_core_functions(self):
        cases = {
            'declared.crk': ('export(core) fn helper() -> i32 { return 1 }\nfn main() {}\n',
                             'only allowed in bundled core.* modules'),
            'scope.crk': ('export(std) fn helper() -> i32 { return 1 }\nfn main() {}\n',
                          'The only export scope is export(core)'),
            'type.crk': ('export(core) type Hidden { value: i32 }\nfn main() {}\n',
                         'Only functions can use export(core)'),
        }
        for name, (source, fragment) in cases.items():
            with self.subTest(case=name):
                self.rejected(self.write(name, source), 'E002', fragment)

    def test_scope_is_part_of_the_declaration_signature(self):
        def signatures(source):
            path = self.write('identity.crk', source)
            identity = build_module_identity(path, source, _parse_module(path, source))
            return {d.declaration_id.name: d.signature_sha256 for d in identity.declarations}
        body = 'fn before() -> i32 {{ return 1 }}\n{}fn after() -> i32 {{ return 2 }}\n'
        scoped = signatures(body.format('export(core) '))
        public = signatures(body.format('export '))
        self.assertEqual(scoped['before'], public['before'])
        self.assertNotEqual(scoped['after'], public['after'])


if __name__ == '__main__':
    unittest.main()
