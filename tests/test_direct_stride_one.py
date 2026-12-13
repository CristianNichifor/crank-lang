import unittest

from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter, indexed_offset
from crank_lang.frontend.frontend import Ty
from crank_lang.backends.direct_wasm.wasm_binary import OP, const, local_get

import test_direct_wasm as direct_tests


class DirectStrideOneTests(unittest.TestCase):
    def test_indexed_offset_preserves_exact_nonunit_and_zero_stride_code(self):
        index = local_get(3)
        wrapped = index + OP['i32.wrap_i64']
        self.assertEqual(indexed_offset(index, 1), wrapped)
        self.assertEqual(indexed_offset(index, 8),
                         wrapped + const(8, 'i32') + OP['i32.mul'])
        self.assertEqual(indexed_offset(index, 0),
                         wrapped + const(0, 'i32') + OP['i32.mul'])

    def test_element_and_cached_element_use_physical_layout_stride(self):
        runner = direct_tests.DirectWasmTests()
        checker = runner.checked('''
            type Byte { value: u8 }
            type Padded { prefix: u8, value: i32 }
            type Empty {}
            export extern "C" fn byte_at(index: usize) -> u8 {
                let values = [2]Byte {Byte {value: 13 as u8}, Byte {value: 29 as u8}}
                return values[index].value
            }
            export extern "C" fn padded_at(index: usize) -> i32 {
                let values = [2]Padded {
                    Padded {prefix: 1 as u8, value: 41},
                    Padded {prefix: 2 as u8, value: 73}
                }
                return values[index].value
            }
            fn sum_bytes(values: []u8) -> i32 {
                mut total = 0
                for byte in values { total += byte as i32 }
                return total
            }
            export extern "C" fn cached_byte_sum() -> i32 {
                let bytes = [3]u8 {3 as u8, 5 as u8, 7 as u8}
                return sum_bytes(bytes[0..3])
            }
        ''')
        backend = DirectWasmBackend(checker)
        byte_stride = backend.layouts.layout(Ty('Byte'), 'wasm32').size
        padded_stride = backend.layouts.layout(Ty('Padded'), 'wasm32').size
        empty_stride = backend.layouts.layout(Ty('Empty'), 'wasm32').size
        empty_array_size = backend.layouts.layout(
            Ty('array', Ty('Empty'), 0), 'wasm32').size
        self.assertEqual((byte_stride, padded_stride), (1, 8))
        # Empty records and zero-length arrays have physical sentinel storage.
        self.assertEqual((empty_stride, empty_array_size), (1, 1))

        emitter = object.__new__(MemoryEmitter)
        emitter.layout = lambda ty: backend.layouts.layout(ty, 'wasm32')
        emitter.data = lambda address, ty: address
        index = local_get(3)
        for element_type, stride in ((Ty('Byte'), byte_stride),
                                     (Ty('Padded'), padded_stride),
                                     (Ty('Empty'), empty_stride)):
            with self.subTest(element_type=element_type):
                array_type = Ty('array', element_type, 2)
                expected_index = index + OP['i32.wrap_i64']
                if stride != 1:
                    expected_index += const(stride, 'i32') + OP['i32.mul']
                self.assertEqual(
                    emitter.element(local_get(2), array_type, index),
                    local_get(2) + expected_index + OP['i32.add'])
                self.assertEqual(
                    emitter.cached_element((4, 5), array_type, index),
                    local_get(4) + expected_index + OP['i32.add'])

    def test_byte_and_padded_indexing_match_reference_and_keep_bounds_traps(self):
        runner = direct_tests.DirectWasmTests()
        checker = runner.checked('''
            type Byte { value: u8 }
            type Padded { prefix: u8, value: i32 }
            fn sum_bytes(values: []u8) -> i32 {
                mut total = 0
                for byte in values { total += byte as i32 }
                return total
            }
            fn choose_index(trace: mut i32) -> usize {
                trace += 1
                return 1
            }
            export extern "C" fn index_once() -> i32 {
                mut trace = 0
                let values = [2]i32 {4, 5}
                let value = values[choose_index(mut trace)]
                return value * 10 + trace
            }
            export extern "C" fn byte_at(index: usize) -> u8 {
                let values = [2]Byte {Byte {value: 13 as u8}, Byte {value: 29 as u8}}
                return values[index].value
            }
            export extern "C" fn padded_at(index: usize) -> i32 {
                let values = [2]Padded {
                    Padded {prefix: 1 as u8, value: 41},
                    Padded {prefix: 2 as u8, value: 73}
                }
                return values[index].value
            }
            export extern "C" fn cached_byte_sum() -> i32 {
                let bytes = [3]u8 {3 as u8, 5 as u8, 7 as u8}
                return sum_bytes(bytes[0..3])
            }
        ''')
        cases = [('index_once', []),
                 ('byte_at', ['0']), ('byte_at', ['1']), ('byte_at', ['2']),
                 ('padded_at', ['0']), ('padded_at', ['1']), ('padded_at', ['2']),
                 ('cached_byte_sum', [])]
        expected = [{'value': '51'},
                    {'value': '13'}, {'value': '29'}, {'trap': True},
                    {'value': '41'}, {'value': '73'}, {'trap': True},
                    {'value': '15'}]
        self.assertEqual(runner.differential(checker, cases), expected)


if __name__ == '__main__':
    unittest.main()
