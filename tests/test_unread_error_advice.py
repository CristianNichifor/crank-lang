"""E151 advice for repeated writes whose success offsets are unused."""
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower


WRITE = 'binary.write_u16(mut out, 0, 1, binary.Endian.Little)'


class UnreadErrorAdviceTests(unittest.TestCase):
    def checked(self, statements):
        source = f'''import "core:binary"
fn main() -> i32 {{
    mut out = [2]u8 {{ repeat 0 }}
    {statements}
    return 0
}}
'''
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        return lower(checker)

    def test_each_unread_result_points_to_handling_without_another_binding(self):
        handled = WRITE + ' catch { return 1 }'
        for first, name in ((f'let a = {WRITE}', 'a'), (handled, 'b')):
            with self.subTest(name=name):
                with self.assertRaises(Fault) as caught:
                    self.checked(f'{first}\n    let b = {WRITE}')
                diagnostic = caught.exception.diagnostic
                self.assertEqual((diagnostic.code, diagnostic.token.text), ('E151', name))
                self.assertIn('catch', diagnostic.hint)
                self.assertIn('try', diagnostic.hint)
                self.assertIn('Omit the binding', diagnostic.hint)
                self.assertNotIn('let _', diagnostic.hint)

    def test_standalone_catches_handle_both_writes(self):
        statement = WRITE + ' catch { return 1 }'
        self.assertEqual(Interpreter(self.checked(f'{statement}\n    {statement}')).run(), 0)

    def test_standalone_try_propagates_second_write_failure(self):
        source = '''import "core:binary"
fn write_header(out: mut []u8) -> binary.Error!void {
    try binary.write_u16(mut out, 0, 1, binary.Endian.Little)
    try binary.write_u16(mut out, 2, 513, binary.Endian.Little)
}
fn main() -> i32 {
    mut short = [2]u8 { repeat 0 }
    write_header(mut short) catch { return 1 }
    return 0
}
'''
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        self.assertEqual(Interpreter(lower(checker)).run(), 1)
