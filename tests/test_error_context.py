"""Call-site source strings are ordinary static literals after namespace resolution."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ParseCache, compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower


class ErrorContextTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cache = ParseCache()

    def run_file(self, path):
        _, checker, diagnostics, _ = compile_path(path, parse_cache=self.cache)
        self.assertEqual(diagnostics, [])
        lines = []
        Interpreter(lower(checker), lines.append).run()
        return lines

    def test_identical_source_at_new_basename(self):
        path = self.root / 'before.crk'
        path.write_text('import "base:source" as loc\nfn main() { print(loc.location()) }\n')
        self.assertEqual(self.run_file(path), ['before.crk:2:23'])
        renamed = path.rename(self.root / 'after.crk')
        self.assertEqual(self.run_file(renamed), ['after.crk:2:23'])

    def test_cached_generic_import_keeps_definition_location(self):
        path = self.root / 'main.crk'
        helper = self.root / 'helper.crk'
        path.write_text('import helper.{site}\nfn main() { print(site(i32, 1)) }\n')
        body = 'import "base:source" as s\npub fn site(comptime T: Type, x: T) -> str { return s.location() }\n'
        helper.write_text(body)
        expected = f'helper.crk:2:{body.splitlines()[1].index("location") + 1}'
        self.assertEqual(self.run_file(path), [expected])
        self.assertEqual(self.run_file(path), [expected])
        self.assertGreaterEqual(self.cache.hits, 2)
        helper.write_text('\n' + body)
        self.assertEqual(self.run_file(path), [expected.replace(':2:', ':3:')])

    def test_invalid_source_calls(self):
        path = self.root / 'bad.crk'
        for expression, code in [('source.location(1)', 'E108'), ('source.unknown()', 'E204'),
                                 ('source.location', 'E108')]:
            with self.subTest(expression=expression):
                path.write_text('import "base:source"\nfn main() { print(' + expression + ') }\n')
                try:
                    _, _, errors, _ = compile_path(path, parse_cache=self.cache)
                except Fault as fault:
                    errors = [fault.diagnostic]
                self.assertEqual(errors[0].code, code)
                self.assertNotIn('@source', errors[0].message)
