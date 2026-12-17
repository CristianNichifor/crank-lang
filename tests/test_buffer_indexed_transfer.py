"""Indexed slot transfer regression checks."""
from pathlib import Path
import tempfile
import unittest
from crank_lang.backends.c.backend import build, native_call
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar

FIXTURE = Path(__file__).parent / 'pass/buffer-replace-swap-remove.crk'

class IndexedTransferTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct

    def rejected(self, source, code):
        _, _, checker, diagnostics = compile_source(source)
        if diagnostics:
            self.assertIn(code, [d.code for d in diagnostics])
        else:
            with self.assertRaises(Fault) as caught:
                lower(checker)
            self.assertEqual(caught.exception.diagnostic.code, code)

    def test_owned_and_copyable_transfers_on_reused_instances(self):
        checker = self.checked(FIXTURE.read_text())
        ir = lower(checker)
        vm = Interpreter(ir)
        for _ in range(3):
            self.assertEqual(vm.run('probe'), 17)
            self.assertEqual(vm.live, 0)
        calls = [('probe', [])] * 3
        expected = [{'value': '17'}] * 3
        self.assertEqual(self.direct(checker, calls), expected)
        if scalar.CLANG:
            for optimize in (False, True):
                with self.subTest(optimize=optimize), tempfile.TemporaryDirectory() as temp:
                    build(ir, temp, target='both', optimize=optimize)
                    self.assertEqual(self.execute(Path(temp), calls), expected)
                    for _ in range(3):
                        self.assertEqual(native_call(temp, 'probe', []), 17)

    def test_mutability_type_move_and_overlap_rejections(self):
        for operation, tail in [('buffer.replace', ', 0, 7'), ('buffer.swap_remove', ', 0')]:
            for params, expression, code in [
                ('rows:mut Buffer(i32)', f'{operation}(rows{tail})', 'E111'),
                ('rows:Buffer(i32)', f'{operation}(mut rows{tail})', 'E110'),
                ('rows:mut [2]i32', f'{operation}(mut rows{tail})', 'E122'),
                ('rows:mut Buffer(i32)', f'let view = view(rows) {operation}(mut rows{tail}) print(view.len)', 'E172'),
            ]:
                with self.subTest(expression=expression):
                    self.rejected(f'fn f({params}) {{ {expression} }}', code)
        for expression in ['buffer.replace(mut rows, take(mut rows), 7)', 'buffer.replace(mut rows, 0, buffer.pop(mut rows) catch 0)',
                           'buffer.swap_remove(mut rows, take(mut rows))']:
            with self.subTest(expression=expression):
                self.rejected('fn take(rows:mut Buffer(i32)) -> usize { return rows.len } '
                              f'fn f(rows:mut Buffer(i32)) {{ {expression} }}', 'E172')
        for expression in ['buffer.replace(mut rows, 0 as i32, 7)', 'buffer.swap_remove(mut rows, 0 as i32)', 'buffer.replace(mut rows, 0, true)']:
            with self.subTest(expression=expression):
                self.rejected(f'fn f(rows:mut Buffer(i32)) {{ {expression} }}', 'E103')
        prefix = 'type Item { bytes:Buffer(u8) } '
        self.rejected(prefix + 'fn f(rows:mut Buffer(Item), item:Item) { buffer.replace(mut rows, 0, item) }', 'E160')
        self.rejected(prefix + 'fn f(rows:mut Buffer(Item), item:Item) { buffer.replace(mut rows, 0, move item) print(item.bytes.len) }', 'E160')

    def test_fallible_offer_precedes_even_invalid_index(self):
        checker = self.checked('''import "base:mem"

error Error { include mem.Error, OfferFailed = "offer failed" }

            type Item { bytes:Buffer(u8) }
            fn offer() -> Error!Item { fail Error.OfferFailed }
            fn expected() -> Error!void { fail Error.OfferFailed }
            fn attempt(rows:mut Buffer(Item), index:usize) -> Error!void {
                buffer.replace(mut rows, index, try offer())
                return
            }
            fn work(index:usize) -> Error!i32 {
                mut heap = system_allocator()
                mut rows = try buffer.reserve(Item, mut heap, 1)
                try buffer.push(mut rows, Item {bytes:try buffer(u8, mut heap, 1)})
                assert(attempt(mut rows, index) == expected())
                assert_equal(rows.len, 1)
                assert_equal(rows[0].bytes.len, 1)
                return rows.len as i32
            }
            export extern "C" fn probe(index:usize) -> i32 {
                let result = work(index) catch -1
                assert_equal(live_allocations(), 0)
                return result
            }
        ''')
        ir = lower(checker)
        vm = Interpreter(ir)
        fn = ir.functions[ir.exports['probe']]
        for index in (0, 1, 2**64 - 1):
            self.assertEqual(vm.invoke(fn, {'index': Cell(index)}), 1)
            self.assertEqual(vm.live, 0)
        calls = [('probe', [str(i)]) for i in (0, 1, 2**64 - 1)]
        expected = [{'value': '1'}] * 3
        self.assertEqual(self.direct(checker, calls), expected)
        if scalar.CLANG:
            with tempfile.TemporaryDirectory() as temp:
                build(ir, temp, target='both', optimize=True)
                self.assertEqual(self.execute(Path(temp), calls), expected)
                for _, args in calls:
                    self.assertEqual(native_call(temp, 'probe', args), 1)

    def test_prefix_bounds_before_wasm_index_narrowing(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        checker = self.checked('''import "base:mem"

error Error { include mem.Error }

            fn replace(index:usize) -> Error!i32 {
                mut heap = system_allocator()
                mut rows = try buffer.reserve(i32, mut heap, 8)
                try buffer.push(mut rows, 3)
                return buffer.replace(mut rows, index, 7)
            }
            fn remove(index:usize) -> Error!i32 {
                mut heap = system_allocator()
                mut rows = try buffer.reserve(i32, mut heap, 8)
                try buffer.push(mut rows, 3)
                return buffer.swap_remove(mut rows, index)
            }
            export extern "C" fn change(index:usize) -> i32 { return replace(index) catch -1 }
            export extern "C" fn take(index:usize) -> i32 { return remove(index) catch -1 }
        ''')
        ir = lower(checker)
        for name in ('change', 'take'):
            for index in (1, 7, 2**32, 2**64 - 1):
                with self.subTest(engine='interpreter', name=name, index=index):
                    vm = Interpreter(ir)
                    fn = ir.functions[ir.exports[name]]
                    with self.assertRaises(Fault) as caught:
                        vm.invoke(fn, {'index': Cell(index)})
                    self.assertEqual(caught.exception.diagnostic.code, 'R004')
        for engine in ('direct', 'clang'):
            if engine == 'clang' and not scalar.CLANG:
                continue
            with tempfile.TemporaryDirectory() as temp:
                if engine == 'direct':
                    build_direct(ir, temp)
                else:
                    build(ir, temp, target='wasm', optimize=True)
                for name in ('change', 'take'):
                    for index in (1, 7, 2**32, 2**64 - 1):
                        with self.subTest(engine=engine, name=name, index=index):
                            # Fresh instance per call; no post-trap recovery claim.
                            self.assertEqual(self.execute(Path(temp), [(name, [str(index)])]), [{'trap': True}])

if __name__ == '__main__':
    unittest.main()
