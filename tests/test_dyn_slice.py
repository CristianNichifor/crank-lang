"""A borrowed method argument cannot become a second result origin."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, nodes, verification

SOURCE = Path(__file__).parent / 'pass' / 'dyn-slice.crk'


class DynSliceTests(unittest.TestCase):
    def reject(self, text, code):
        with TemporaryDirectory() as work:
            path = Path(work) / 'invalid.crk'
            path.write_text(text)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                self.assertEqual(diagnostics[0].code, code, diagnostics)
            else:
                with self.assertRaises(Fault) as failed:
                    lower(checker)
                self.assertEqual(failed.exception.diagnostic.code, code)

    def test_only_read_only_scalar_slice_arguments(self):
        for signature in ('data: []u8) -> []u8', 'data: mut []i32) -> i32',
                          'data: []Item) -> i32', 'data: []u8) -> E![]u8'):
            with self.subTest(signature=signature):
                self.reject(f"""type Item {{ number: i32 }}
error E {{ Empty }}
trait Read {{ fn get(self: ref Self, {signature} }}
fn check(value: ref dyn Read) {{}}
fn main() {{}}
""", 'E228')

    def test_cannot_read_exclusive_receiver_via_slice(self):
        self.reject("""trait Add { fn accumulate(self: mut Self, data: []i32) }
type Offset { bias: [3]i32 }
impl Add for Offset {
    fn accumulate(self: mut Self, data: []i32) { self.bias[0] += data[0] }
}
fn main() {
    mut state = Offset { bias: [3]i32 { 4, 6, 8 } }
    let data = state.bias[1..3]
    let counter: mut dyn Add = dyn(Add, mut state)
    Add.accumulate(mut counter, data)
}
""", 'E172')

    def test_verifier_distinguishes_slice_element_types(self):
        with verification('native'):
            _, checker, diagnostics, _ = compile_path(SOURCE)
            self.assertEqual(diagnostics, [])
            ir = lower(checker)
            concrete_calls(ir, 'valid')
            call = next(n for name, fn in ir.functions.items() if name.startswith('dyn$Scan$call')
                        for n in nodes(fn.children) if n.attrs.get('indirect'))
            arg = call.children[2]
            self.assertEqual(arg.attrs['resolved'].name, 'slice')
            arg.attrs['resolved'] = Ty('slice', Ty('f32'))
            with self.assertRaisesRegex(IRInvariantError, 'argument'):
                concrete_calls(ir, 'corrupt')
