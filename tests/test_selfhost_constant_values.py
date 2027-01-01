"""Checked integer constants in the bounded parser, compared to Python's first fault."""
from io import BytesIO
import unittest

from crank_lang.interpreter.runtime import Interpreter
from tests.test_selfhost_parser import DRIVER
from tools.checks.conformance import checked
from tools.checks.selfhost_inventory import parser_result
from tools.checks.selfhost_trees import SourceParser


class ConstantValueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.program = checked(DRIVER)

    def compare(self, source, code=None):
        output = []
        result = Interpreter(self.program, output.append, input_reader=BytesIO(source.encode()).read,
                             limit=500_000).run()
        self.assertIsNone(result.error)
        self.assertEqual(result.value, 0)
        report = parser_result(SourceParser(source), ('\n'.join(output) + '\n').encode())
        self.assertEqual(report['status'], 'diagnostic_match' if code else 'match', report)
        if code:
            self.assertEqual(output[0].split()[1], code)

    def test_integer_bounds_and_intermediate_values(self):
        for expression in (
            'u64 = 18446744073709551615 + 1', 'i64 = -9223372036854775808 / -1',
            'u64 = 18446744073709551616', 'i8 = -129', 'u8 = 0 - 1', 'i16 = 32767 + 1',
            'u16 = 256 * 256', 'i32 = 1 << -1', 'u32 = 1 >> 32', 'usize = 1 << 64',
            'i32 = 9 % 0', 'u8 = (255 + 1) - 1', 'u8 = 0b11001000 + 100',
            "i8 = '\\xff'", 'i32 = -(-2147483648)',
        ):
            with self.subTest(expression=expression):
                self.compare('const N:' + expression, 'E706')

    def test_dependency_order_and_first_fault(self):
        self.compare('const N:u8 = A const A:i64 = 256', 'E706')
        self.compare('const N:i32 = 9 / ZERO const ZERO:i32 = 2 - 2', 'E706')
        self.compare('const A:i32 = B + 1 const B:i32 = C const C:i32 = B', 'E707')
        self.compare('const A:i32 = A', 'E707')
        self.compare('type Byte = u8 const N:Byte = 256', 'E706')
        self.compare('const A:i32 = 1 / 0 fn bad( {}', 'E002')

    def test_valid_boundaries_reuse_and_deferred_types(self):
        for source in (
            'const M:i64 = -9223372036854775808 const N:u64 = 0xffffffffffffffff',
            'const N:usize = 1 << 63 const MAX:u64 = 18446744073709551615',
            'const M:i8 = -128 >> 2 const N:i8 = -9 % 4 const X:i8 = 5 * -4',
            'const N:i32 = A + A const A:i32 = 42',
            'const N:i32 = -7 / 3 const X:i32 = 253 - N',
            'import "sample"\nconst N: i32 = sample.VALUE',
            'import "data"\nconst VALUE:data.Item = data.Item { x: 1 }',
            'enum Choice { Some(u8) } const X:Choice = Choice.Some(1)',
        ):
            with self.subTest(source=source):
                self.compare(source)
