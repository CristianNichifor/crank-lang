"""Report invalid endian field types and retain the user's specialization site."""
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower


class BinaryPairErrors(unittest.TestCase):
    def rejected(self, expression, operation, field_type):
        source = f'''import "core:binary"
fn main() -> binary.Error!void {{
    mut data = [16]u8 {{ repeat 0 }}
    {expression}
}}
'''
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        with self.assertRaises(Fault) as caught:
            lower(checker)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E380")
        self.assertIn(field_type, diagnostic.message)
        self.assertIn("16, 32 or 64 bits", diagnostic.message)
        self.assertTrue(any(operation in note and token.start == source.index(operation + "(") + len(operation)
                            for note, token in diagnostic.notes))
        return diagnostic.hint

    def test_byte_fields_get_byte_access_advice(self):
        for expression, operation, field in (
            ("let pair = try binary.read_pair(u8, u32, data, 0, binary.Endian.Big)", "read_pair", "u8"),
            ("try binary.write_pair(mut data, 0, 3 as u16, -1 as i8, binary.Endian.Little)", "write_pair", "i8"),
        ):
            with self.subTest(field=field):
                self.assertIn("data[at]", self.rejected(expression, operation, field))

    def test_non_integer_fields_get_integer_encoding_advice(self):
        for expression, operation, field in (
            ("let pair = try binary.read_pair(u32, f32, data, 0, binary.Endian.Little)", "read_pair", "f32"),
            ("try binary.write_pair(bool, i16, mut data, 0, true, 1, binary.Endian.Big)", "write_pair", "bool"),
        ):
            with self.subTest(field=field):
                hint = self.rejected(expression, operation, field)
                self.assertIn("integer field", hint)
                self.assertNotIn("data[at]", hint)
