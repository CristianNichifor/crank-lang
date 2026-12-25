"""Internal scalar/address ABI and wasm32 storage agreement."""
from types import SimpleNamespace
import unittest

from crank_lang.frontend.frontend import Ty, VOID
from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.backends.direct_wasm.wasm_abi import (SCALARS, is_aggregate, signature, align, STACK_BOTTOM,
                      MEMORY_PAGES, ALIGNMENT)
from crank_lang.backends.shared.resource_profile import STACK_TOP


def fn(params=(), result=VOID, using=None):
    return SimpleNamespace(attrs={'return': result, 'using': using, 'params': [
        SimpleNamespace(attrs={'type': ty, 'mutable': mutable, 'comptime': False})
        for ty, mutable in params]})


class WasmABITests(unittest.TestCase):
    def test_scalar_signatures_keep_widths_and_void(self):
        for name, wasm_type in SCALARS.items():
            ty = Ty(name)
            self.assertFalse(is_aggregate(ty))
            self.assertEqual(signature(fn([(ty, False)], ty)), ((wasm_type,), wasm_type))
        self.assertFalse(is_aggregate(VOID))
        self.assertEqual(signature(fn()), ((), None))
        self.assertEqual(signature(fn([(Ty('usize'), False)])), (('i64',), None))

    def test_aggregate_results_and_mutable_parameters(self):
        for ty in (Ty('Record'), Ty('Enum'), Ty('array', Ty('u8'), 0),
                   Ty('str'), Ty('slice', Ty('i64')), Ty('error', Ty('i32'))):
            self.assertTrue(is_aggregate(ty))
            self.assertEqual(signature(fn([(Ty('f64'), False), (ty, False),
                                           (Ty('i64'), True)], ty)),
                             (('i32', 'f64', 'i32', 'i32'), None))
        self.assertEqual(signature(fn([(Ty('Record'), True)], Ty('usize'))), (('i32',), 'i64'))

    def test_context_pointer_follows_sret_and_ordinary_arguments(self):
        params = [(Ty('f64'), False), (Ty('i64'), False)]
        self.assertEqual(signature(fn(params, Ty('Record'), 'Counter')),
                         (('i32', 'f64', 'i64', 'i32'), None))
        self.assertEqual(signature(fn(params, Ty('i64'), 'Counter')),
                         (('f64', 'i64', 'i32'), 'i64'))
        self.assertEqual(signature(fn(using='IO')), (('i32',), None))

    def test_wasm32_layout_controls_storage_not_value_width(self):
        fields = [SimpleNamespace(value='byte', attrs={'type': Ty('u8')}),
                  SimpleNamespace(value='size', attrs={'type': Ty('usize')})]
        records = {'Record': SimpleNamespace(kind='type', children=fields),
                   'Empty': SimpleNamespace(kind='type', children=[])}
        layouts = BackendLayouts(records)
        record = layouts.layout(Ty('Record'), 'wasm32')
        self.assertEqual((record.size, record.alignment, record.offset('f_size')), (16, 8, 8))
        self.assertEqual(layouts.layout(Ty('u8'), 'wasm32').size, 1)
        self.assertEqual(layouts.layout(Ty('bool'), 'wasm32').size, 1)
        self.assertEqual(layouts.layout(Ty('usize'), 'wasm32').size, 8)
        self.assertEqual(layouts.layout(Ty('Empty'), 'wasm32').size, 1)
        self.assertEqual(layouts.layout(Ty('array', Ty('i64'), 0), 'wasm32').size, 8)
        descriptor = layouts.layout(Ty('str'), 'wasm32')
        self.assertEqual((descriptor.size, descriptor.offset('len')), (16, 8))

    def test_frame_alignment_and_stack_constants(self):
        self.assertEqual((STACK_BOTTOM, STACK_TOP, MEMORY_PAGES, ALIGNMENT), (1024, 65536, 1, 16))
        self.assertEqual(STACK_TOP, MEMORY_PAGES * 65536)
        self.assertEqual(align(STACK_BOTTOM), STACK_BOTTOM)
        for size, expected in [(0, 0), (1, 16), (16, 16), (17, 32)]:
            self.assertEqual(align(size), expected)
        self.assertEqual(align(9, 8), 16)
        capacity = STACK_TOP - STACK_BOTTOM
        self.assertEqual(align(capacity), capacity)
        self.assertGreater(align(capacity + 1), capacity)
        for size, alignment in [(-1, 16), (True, 16), (1, 0), (1, 3), (1, True)]:
            with self.assertRaises(ValueError):
                align(size, alignment)

    def test_nonconcrete_signatures_fail(self):
        for invalid in (fn([(VOID, False)]), fn([(Ty('Type'), False)]),
                        fn(result=Ty('Type'))):
            with self.assertRaises(ValueError):
                signature(invalid)
        generic = fn([(Ty('i32'), False)])
        generic.attrs['params'][0].attrs['comptime'] = True
        with self.assertRaises(ValueError):
            signature(generic)


if __name__ == '__main__':
    unittest.main()
