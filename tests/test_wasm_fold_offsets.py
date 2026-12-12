import unittest

from crank_lang.backends.direct_wasm.wasm_binary import OP, const, local_get, local_set, memory_op
from crank_lang.backends.direct_wasm.wasm_code import FOLD_LIMIT, fold_offsets


class FoldOffsets(unittest.TestCase):
    def test_load_takes_the_constant_as_its_offset(self):
        code = local_get(0) + const(8, 'i32') + OP['i32.add'] + memory_op('i64.load', offset=4)
        self.assertEqual(fold_offsets(code), local_get(0) + memory_op('i64.load', offset=12))

    def test_chained_constants_fold_together(self):
        code = (local_get(0) + const(8, 'i32') + OP['i32.add'] + const(200, 'i32') + OP['i32.add']
                + memory_op('f64.load'))
        self.assertEqual(fold_offsets(code), local_get(0) + memory_op('f64.load', offset=208))

    def test_store_address_is_found_below_its_value(self):
        value = local_get(1) + memory_op('f64.load', offset=16) + local_get(2) + OP['f64.convert_i64_s'] + OP['f64.mul']
        code = local_get(0) + const(24, 'i32') + OP['i32.add'] + value + memory_op('f64.store')
        self.assertEqual(fold_offsets(code), local_get(0) + value + memory_op('f64.store', offset=24))

    def test_store_value_ending_in_a_constant_add_is_kept(self):
        code = local_get(0) + local_get(1) + const(8, 'i32') + OP['i32.add'] + memory_op('i32.store')
        self.assertEqual(fold_offsets(code), code)

    def test_negative_and_address_sized_constants_are_kept(self):
        for value in (-8, FOLD_LIMIT, 65536):
            code = local_get(0) + const(value, 'i32') + OP['i32.add'] + memory_op('i32.load')
            self.assertEqual(fold_offsets(code), code)

    def test_value_spanning_a_call_or_block_is_kept(self):
        for middle in (OP['call'] + b'\x00', OP['block'] + b'\x7f' + local_get(1) + OP['end']):
            code = local_get(0) + const(8, 'i32') + OP['i32.add'] + middle + memory_op('i32.store')
            self.assertEqual(fold_offsets(code), code)

    def test_statement_before_the_address_is_untouched(self):
        head = local_get(3) + const(8, 'i32') + OP['i32.add'] + local_set(4)
        code = head + local_get(0) + local_get(1) + memory_op('i32.store')
        self.assertEqual(fold_offsets(code), code)


if __name__ == '__main__':
    unittest.main()
