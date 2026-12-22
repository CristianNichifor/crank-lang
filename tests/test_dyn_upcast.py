"""Supertrait projections preserve the declaring method and loan."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification

SOURCE = Path(__file__).parent / 'pass' / 'dyn-upcast.crk'
BASE = SOURCE.read_text().split('fn main')[0]


class SupertraitViews(unittest.TestCase):
    def checked(self, source):
        with TemporaryDirectory() as work, verification('native'):
            path = Path(work) / 'main.crk'
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                d = diagnostics[0]
                raise Fault(d.code, d.message, d.token, d.hint)
            return lower(checker)

    def test_upcast_tables_and_field(self):
        ir = self.checked(BASE + '''
type Slot { item: ref dyn Both }
fn main() {
    let a = Item { value: 5 }
    let slot = Slot { item: dyn(Both, ref a) }
    print(plus(slot.item))
}
''')
        table = ir.records['dyn$Both$table']
        self.assertEqual([f.value for f in table.children], ['code0', 'code1', 'code2', 'code3', '$up$Left', '$up$Right'])

    def test_no_downcast_or_unrelated_conversion(self):
        for result, arg in [('run', 'Right'), ('plus', 'Left'), ('minus', 'Root')]:
            with self.subTest(arg=arg), self.assertRaises(Fault) as failed:
                self.checked(BASE + f'fn wrong(v: ref dyn {arg}) {{ print({result}(v)) }} fn main() {{}}')
            self.assertEqual(failed.exception.diagnostic.code, 'E228')

    def test_upcast_borrows_original_through_defer_and_siblings(self):
        for use in ('a.value += 1 print(plus(v))', 'defer check(v) a.value += 1', 'touch(v, mut a)'):
            with self.subTest(use=use), self.assertRaises(Fault) as failed:
                self.checked(BASE + '''
fn check(v: ref dyn Right) { print(plus(v)) }
fn touch(v: ref dyn Right, a: mut Item) { a.value = plus(v) }
fn main() {
    mut a = Item { value: 5 }
    let v: ref dyn Both = dyn(Both, ref a)
    ''' + use + '\n}')
            self.assertIn(failed.exception.diagnostic.code, {'E171', 'E172', 'E112'})
