"""Returned exclusive trait views remain bound to a single live caller place."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, verification

SOURCE = Path(__file__).parent / 'fixtures' / 'dyn-mut-return.crk'
API, BODY = SOURCE.read_text().split('fn run()', 1)
BIND = 'mut n = Count { value: 1 } let a: mut dyn Counter = lend(mut n) '
REBORROW = BIND + 'let b: mut dyn Counter = forward(mut a) '


class ExclusiveReturnTests(unittest.TestCase):
    def reject(self, source, code):
        with TemporaryDirectory() as work:
            path = Path(work) / 'main.crk'
            path.write_text(API + source)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                self.assertEqual(diagnostics[0].code, code, diagnostics)
                return diagnostics[0]
            else:
                with self.assertRaises(Fault) as failed:
                    lower(checker)
                self.assertEqual(failed.exception.diagnostic.code, code)
                return failed.exception.diagnostic

    def test_only_the_mutable_parameter_can_escape(self):
        for param, body, code in (
                ('x: Count', '', 'E171'), ('x: ref Count', '', 'E171'),
                ('x: mut Count, y: mut Count', '', 'E171'),
                ('x: mut Count', 'mut y = x return dyn(Counter, mut y)', 'E713'),
                ('x: mut Count', 'if true { mut x = Count { value: 8 } return dyn(Counter, mut x) }', 'E713')):
            with self.subTest(param=param, body=body):
                self.reject(f'fn bad({param}) -> mut dyn Counter {{ {body} return dyn(Counter, mut x) }} fn main() {{}}', code)

    def test_incompatible_lenders(self):
        for body in ('let b: mut dyn Counter = lend(n)', 'let b: mut dyn Counter = forward(a)',
                     'let b: mut dyn Counter = lend(mut Count { value: 1 })'):
            with self.subTest(body=body):
                self.reject('fn main() { ' + BIND + body + ' }', 'E171')

    def test_parent_suspended_until_last_use(self):
        for access in ('print(n.value)', 'n.value = 6', 'Counter.add(mut a, 1)',
                       'let c: mut dyn Counter = forward(mut a)', 'let c: mut dyn Counter = lend(mut n)'):
            for deferred in (False, True):
                read = 'Counter.add(mut b, 3)'
                body = 'defer ' + read + ' ' + access if deferred else access + ' ' + read
                with self.subTest(access=access, deferred=deferred):
                    self.reject('fn main() { ' + REBORROW + body + ' }', 'E172')

    def test_conflict_marks_the_forwarded_view_and_its_deferred_use(self):
        source = """fn main() {
    mut n = Count { value: 1 }
    let a: mut dyn Counter = lend(mut n)
    let b: mut dyn Counter = forward(mut a)
    defer Counter.add(mut b, 3)
    Counter.add(mut a, 1)
}
"""
        diagnostic = self.reject(source, 'E172')
        self.assertIn('exclusive trait view', diagnostic.message)
        self.assertIn('Deferred calls', diagnostic.hint)
        self.assertEqual([(t.text, t.line - API.count('\n')) for _, t in diagnostic.notes],
                         [('n', 2), ('b', 4), ('b', 5)])
        self.assertIn('source order', diagnostic.notes[-1][0])

    def test_imported_exclusive_result(self):
        with TemporaryDirectory() as work, verification('native'):
            path = Path(work) / 'main.crk'
            path.with_name('api.crk').write_text(API.replace('trait Counter', 'pub trait Counter').replace(
                'type Count', 'pub type Count').replace('fn lend', 'pub fn lend').replace('fn forward', 'pub fn forward'))
            path.write_text('import api.{Counter, Count, lend, forward}\nfn run()' + BODY)
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            lower(checker)

    def test_replay_checks_constructor_and_forwarded_lenders(self):
        for defect in ('lend', 'forward', 'a', 'b', 'mode'):
            with self.subTest(defect=defect), verification('native'):
                ir = lower(compile_path(SOURCE)[1])
                if defect in ('lend', 'forward'):
                    value = ir.functions[defect].children[0].children[0]
                    if defect == 'lend':
                        value = value.children[1].children[0]
                    value.attrs['binding'] = -1
                else:
                    name = 'b' if defect == 'mode' else defect
                    binding = next(n for n in ir.functions['run'].children if n.value == name)
                    if defect == 'mode':
                        del binding.children[0].children[1].attrs['dyn_forwarded']
                    else:
                        ir.binding_info[binding.attrs['binding']]['origins'].clear()
                with self.assertRaisesRegex(IRInvariantError, 'lender'):
                    concrete_calls(ir, 'replay')

    def test_selectors_cannot_hide_or_replace_the_mutable_lender(self):
        for other in ('ref Count', 'mut Count', 'ref i32', 'Count', 'mut dyn Counter'):
            with self.subTest(other=other):
                self.reject(f'fn bad(k: i32, x: mut Count, y: {other}) -> mut dyn Counter '
                            '{ return dyn(Counter, mut x) } fn main() {}', 'E171')
        helper = 'fn get(k: i32, x: mut Count) -> mut dyn Counter { return dyn(Counter, mut x) } '
        self.reject(helper + 'fn main() { mut n = Count { value: 1 } '
                    'let a: mut dyn Counter = get(1, mut n) n.value = 6 Counter.add(mut a, 1) }', 'E172')

    def test_replay_rejects_scalar_in_place_of_lender(self):
        with TemporaryDirectory() as work, verification('native'):
            path = Path(work) / 'main.crk'
            path.write_text(API + 'fn get(k: i32, x: mut Count) -> mut dyn Counter { return dyn(Counter, mut x) } '
                            'fn main() { mut n = Count { value: 1 } let k = 3 '
                            'let a: mut dyn Counter = get(k, mut n) Counter.add(mut a, 1) }')
            ir = lower(compile_path(path)[1])
            binds = {n.value: n.attrs['binding'] for n in ir.functions['main'].children if n.kind == 'bind'}
            self.assertEqual(ir.binding_info[binds['a']]['origins'], {binds['n']})
            ir.binding_info[binds['a']]['origins'] = {binds['k']}
            with self.assertRaisesRegex(IRInvariantError, 'lender'):
                concrete_calls(ir, 'replay')
