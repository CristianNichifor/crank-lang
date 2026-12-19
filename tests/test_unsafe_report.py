"""crank report unsafe: the unsafe blocks and extern "C" declarations of a whole program."""
import contextlib
import io
import json
import ntpath
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import lock_command
from crank_lang.frontend.modules import compile_path
from crank_lang.semantics.host_uses import Libraries
from crank_lang.tooling.unsafe_report import BUNDLED, NO_PERMISSION, collect, render, report_unsafe

LIB = ('import "base:ptr"\n'
       'extern "C" fn c_work() -> i32;\n'
       'pub fn act() {\n'
       'let x: i32 = 1\n'
       'unsafe { assert(ptr.read(ptr.of(ref x)) == 1) }\n'
       '}\n'
       'pub fn never_called() {\n'
       'unsafe { c_work() }\n'
       '}\n')
MAIN = 'import "lib:lib"\nfn main() { lib.act() }\n'


class UnsafeReportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / 'lib').mkdir()
        (self.root / 'app').mkdir()
        self.entry = self.root / 'app/main.crk'
        (self.root / 'lib/lib.crk').write_text(LIB)
        self.entry.write_text(MAIN)
        self.config = self.root / 'app/crank.toml'

    def table(self, text=''):
        # lib may hold unsafe and extern (E805), and a build reads it only under crank.lock (E802).
        self.config.write_text('[collections]\nlib = "../lib"\n' + text + '[package]\nallow-unsafe = ["lib"]\n')
        self.assertEqual(lock_command(self.root / 'app', out=lambda line: None), 0)

    def report(self):
        _, checker, diagnostics, _ = compile_path(self.entry)
        self.assertEqual([d.message for d in diagnostics], [])
        return collect(checker)

    def places(self, report):
        return [(p['package'], Path(p['file']).name, p['line'], p['kind'], p['allowed'], p['permission']) for p in report['places']]

    def test_lists_every_place_with_the_line_that_allows_it(self):
        self.table('[permissions]\nproject = []\nlib = ["unsafe"]\n')
        report = self.report()
        line = 'lib = ["unsafe"]'
        # Line 8 is in a function that nothing calls: the list is of the source, not of what is reached.
        self.assertEqual(self.places(report), [('lib', 'lib.crk', 2, 'extern', False, line),
                                               ('lib', 'lib.crk', 5, 'unsafe', True, line),
                                               ('lib', 'lib.crk', 8, 'unsafe', True, line)])
        self.assertEqual(report['places'][0]['symbol'], 'c_work')
        self.assertEqual(report['permissions'], str(self.config))
        text = render(report, self.root).splitlines()
        source = Path('lib', 'lib.crk')
        self.assertEqual(text[0], f'lib  {source}:2  extern c_work  not allowed: lib = ["unsafe"]')
        self.assertEqual(text[1], f'lib  {source}:5  unsafe  allowed by lib = ["unsafe"]')
        self.assertEqual(text[-1], f'2 unsafe, 1 extern, 0 export, 1 not allowed; [permissions]: {self.config}')

    def test_report_lists_an_absolute_path_for_a_file_on_another_drive(self):
        source = r'D:\lib\lib.crk'
        report = {'permissions': None, 'places': [
            {'package': 'lib', 'file': source, 'line': 2, 'kind': 'extern',
             'symbol': 'c_work', 'allowed': True, 'permission': None},
        ]}
        with patch('crank_lang.tooling.unsafe_report.os.path.relpath', side_effect=ntpath.relpath):
            text = render(report, r'C:\app')
        self.assertEqual(text.splitlines()[0], f'lib  {source}:2  extern c_work  no [permissions] table limits it')

    def test_a_library_without_a_line_is_allowed_nothing(self):
        self.table('[permissions]\nproject = []\n')
        report = self.report()
        self.assertEqual({(p['allowed'], p['permission']) for p in report['places']}, {(False, None)})
        self.assertIn('not allowed: lib has no line in [permissions]', render(report, self.root))

    def test_without_a_table_nothing_limits_the_places(self):
        self.table()
        report = self.report()
        self.assertIsNone(report['permissions'])
        self.assertEqual({(p['allowed'], p['permission']) for p in report['places']}, {(True, None)})
        self.assertTrue(render(report, self.root).endswith('2 unsafe, 1 extern, 0 export, 0 not allowed; [permissions]: none'))

    def test_command_prints_json_and_text(self):
        self.table('[permissions]\nproject = []\nlib = ["extern", "unsafe"]\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out): self.assertEqual(report_unsafe(str(self.entry), as_json=True), 0)
        report = json.loads(out.getvalue())
        self.assertEqual((report['schema'], report['version']), ('crank.unsafe_report', 1))
        self.assertEqual([p['allowed'] for p in report['places']], [True, True, True])
        out = io.StringIO()
        with contextlib.redirect_stdout(out): self.assertEqual(report_unsafe(str(self.entry)), 0)
        self.assertIn('extern c_work  allowed by lib = ["extern", "unsafe"]', out.getvalue())

    def test_bundled_code_counts_for_its_caller(self):
        # No module of base: or core: has an unsafe block today, so lib stands in for a bundled folder.
        self.table('[permissions]\nproject = []\n')
        bundled = Libraries({str(self.entry): 'project'}, [self.root / 'lib'])
        with patch('crank_lang.frontend.modules.source_libraries', return_value=bundled): report = self.report()
        self.assertEqual(self.places(report), [('lib', 'lib.crk', line, kind, True, BUNDLED)
                                               for line, kind in ((2, 'extern'), (5, 'unsafe'), (8, 'unsafe'))])
        source = Path('lib', 'lib.crk')
        self.assertIn(f'lib  {source}:5  unsafe  allowed by ' + BUNDLED, render(report, self.root))

    def test_check_fails_when_a_place_is_not_allowed(self):
        def status(**options):
            with contextlib.redirect_stdout(io.StringIO()): return report_unsafe(str(self.entry), **options)
        self.table('[permissions]\nproject = []\nlib = ["unsafe"]\n')
        self.assertEqual((status(), status(check=True)), (0, 1))
        self.table('[permissions]\nproject = []\nlib = ["extern", "unsafe"]\n')
        self.assertEqual(status(check=True), 0)
        self.assertEqual(status(check=True, linked=[('--link-library', 'c')]), 1)

    def test_exports_callbacks_and_linked_inputs(self):
        self.table('[permissions]\nproject = []\nlib = ["unsafe"]\n')
        self.entry.write_text(MAIN + 'export extern "C" fn twice(n: i32) -> i32 { return n + n }\n'
                                     'extern "C" fn on_item(n: i32) -> i32 { return n }\n')
        _, checker, diagnostics, _ = compile_path(self.entry)
        self.assertEqual([d.message for d in diagnostics], [])
        report = collect(checker, [('--foreign-object', 'work.o'), ('--link-library', 'c')])
        found = {(p['kind'], p.get('symbol') or p['file']): (p['package'], p['line'], p['allowed'], p['permission']) for p in report['places']}
        self.assertEqual(found['export', 'twice'], ('project', 3, True, NO_PERMISSION))
        self.assertEqual(found['callback', 'on_item'], ('project', 4, False, 'project = []'))
        self.assertEqual(found['foreign-object', 'work.o'], ('project', 0, False, 'project = []'))
        self.assertEqual(found['link-library', 'c'], ('project', 0, False, 'project = []'))
        text = render(report, self.root)
        self.assertIn('project  --link-library c  linked  not allowed: project = []', text)
        source = Path('app', 'main.crk')
        self.assertIn(f'project  {source}:3  export twice  needs no permission', text)
        self.assertTrue(text.endswith(f'2 unsafe, 4 extern, 1 export, 4 not allowed; [permissions]: {self.config}'))


if __name__ == '__main__':
    unittest.main()
