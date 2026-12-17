"""Cross-engine checks for the concrete, copyable Buffer element contract."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build, native_call
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, EnumValue, Interpreter, Result
from crank_lang.backends.direct_wasm.wasm_binary import Module
import test_direct_wasm as scalar


FIXTURES = Path(__file__).parent / 'pass'

OUT_OF_MEMORY = Result(error=EnumValue(1))  # the first variant of mem.Error


class BufferFoundationTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct

    def test_fill_type_boundary(self):
        for declarations, expression, code in [
            ('fn f(a: []u8) {}', 'buffer.fill(mut heap, 0, view([2]u8 {1,2}))', 'E122'),
            ('error Error { Failed }\nfn value() -> Error!i32 { return 1 }', 'buffer.fill(mut heap, 1, value())', 'E122'),
            ('context C { x: i32 }', 'buffer.fill(mut heap, 0, C {x: 1})', 'E122'),
            ('context C { x: i32 } type R { c: C }', 'buffer.fill(mut heap, 1, R {c: C {x: 1}})', 'E122'),
            ('fn empty() {}', 'buffer.fill(mut heap, 1, empty())', 'E122'),
            ('type R { x: i32 }', 'buffer(R, mut heap, 2)', 'E108'),
            ('', 'buffer(bool, mut heap, 2)', 'E108'),
            ('', 'buffer.fill(1, false)', 'E108'),
            ('', 'buffer.fill(mut heap, 1, 2, 3)', 'E108'),
            ('', 'buffer.fill(mut heap, 2 as i32, false)', 'E103'),
        ]:
            with self.subTest(expression=expression):
                source = declarations + ' fn main() { mut heap = system_allocator() let attempt = ' + expression + ' }'
                errors = compile_source(source)[-1]
                self.assertEqual([d.code for d in errors], [code])

    def test_unsupported_element_types_in_signatures(self):
        for declarations, params in [
            ('error Error { Failed }', 'a: Buffer(Error!str)'),
            ('error Error { Failed }', 'a: Buffer(Error!bool)'),
            ('', 'a: Buffer([]u8)'),
            ('error Error { Failed }', 'comptime T: Type, a: Buffer(Error!T)'),
            ('', 'comptime N: usize, a: Buffer([N]u8)'),
        ]:
            with self.subTest(params=params):
                errors = compile_source(declarations + ' fn use(' + params + ') {}')[-1]
                self.assertEqual([d.code for d in errors], ['E122'])

        self.checked('fn use(a: Buffer(str)) {}')  # the bytes of a str are static
        self.checked('type Owner { a: [2]Buffer(i32) } fn use(a: Buffer(Owner)) {}')
        # Nested owners and zero-length owner arrays are storable since nested admission.
        self.checked('fn use(a: Buffer([0]Buffer(u8))) {}')
        self.checked('type Item { a: [2]Buffer(i32) } type Nested { rows: Buffer(Item) } '
                     'fn use(a: Buffer(Nested)) {}')
        for declarations in ['type Node { id: i32, rows: Buffer(Node) }',
                             'enum Tree { Leaf, Branch(Buffer(Tree)) }']:
            with self.subTest(recursive=declarations):
                self.assertIn('E122', [d.code for d in compile_source(declarations + ' fn main() {}')[-1]])

    def test_symbolic_buffer_signatures_recheck_specialized_element(self):
        source = """
            error Error { Empty = "empty" }
            fn consume(comptime T:Type, b:Buffer(T)) {}
            fn empty(comptime T:Type)->Error!Buffer(T) { fail Error.Empty }
            fn use(comptime T:Type)->Error!void {
                let b = try empty(T)
                consume(T, move b)
                return
            }
        """
        lower(self.checked(source + 'fn main()->Error!void { try use(u8) return }'))
        checker = self.checked(source + 'fn main()->Error!void { try use([]u8) return }')
        with self.assertRaises(Fault) as err:
            lower(checker)
        self.assertEqual(err.exception.diagnostic.code, 'E122')

    def test_value_and_evaluation_fixtures_on_reused_instances(self):
        for name in ('buffer-fill-order.crk', 'buffer-fill-values.crk'):
            with self.subTest(name=name):
                checker = self.checked((FIXTURES / name).read_text())
                typed = lower(checker)
                vm = Interpreter(typed)
                for test in typed.tests:
                    vm.test(test)
                    self.assertEqual(vm.live, 0)
                cases = [(f'__test_{i}', []) for i in range(len(typed.tests))] * 3
                expected = [{'value': None}] * len(cases)
                self.assertEqual(self.direct(checker, cases), expected)
                if scalar.CLANG:
                    with tempfile.TemporaryDirectory() as temp:
                        build(checker, temp, target='both')
                        self.assertEqual(self.execute(Path(temp), cases), expected)
                        for export, args in cases:
                            self.assertIsNone(native_call(temp, export, args))

    def test_empty_array_physical_stride_at_exact_cap(self):
        # [0][128]u64 holds no logical values but reserves a 1,024-byte slot.
        # This reaches the true cap without millions of interpreter objects.
        checker = self.checked("""
            import "base:mem"
            error Error { include mem.Error }
            fn capacity(n: usize) -> Error!i32 {
                mut heap = system_allocator()
                let b = try buffer.fill(mut heap, n, [0][128]u64 {})
                if n == 0 { assert_equal(live_allocations(), 0) return 0 }
                assert_equal(live_allocations(), 1)
                assert_equal(b[n - 1].len, 0)
                return b.len as i32
            }
            export extern "C" fn probe(n: usize) -> i32 {
                let result = capacity(n) catch -1
                assert_equal(live_allocations(), 0)
                return result
            }
        """)
        vectors = [(65536, 65536), (65537, -1), (2**54, -1), (0, 0), (3, 3)]
        vm = Interpreter(lower(checker))
        cases = [('probe', [str(n)]) for n, _ in vectors]
        expected = [{'value': str(v)} for _, v in vectors]
        for n, v in vectors:
            self.assertEqual(vm.invoke(vm.checker.functions['probe'], {'n': Cell(n)}), v)
            self.assertEqual(vm.live, 0)
        self.assertEqual(self.direct(checker, cases), expected)
        if scalar.CLANG:
            with tempfile.TemporaryDirectory() as temp:
                build(checker, temp, target='both', optimize=True)
                self.assertEqual(self.execute(Path(temp), cases), expected)
                self.assertEqual([native_call(temp, name, args) for name, args in cases],
                                 [v for _, v in vectors])

    def test_interpreter_copy_failure_and_operand_order(self):
        checker = self.checked("""
            import "base:mem"
            error Error { include mem.Error }
            type Row { mark: i32 }
            fn count(n: usize, trace: mut i32) -> usize { trace = trace * 10 + 1 return n }
            fn index(i: usize, trace: mut i32) -> usize { trace = trace * 10 + 2 return i }
            fn probe(n: usize, i: usize, seeds: [1]Row, trace: mut i32) -> Error!i32 {
                mut heap = system_allocator()
                let b = try buffer.fill(mut heap, count(n, mut trace), seeds[index(i, mut trace)])
                if n == 0 { return 0 }
                return b[n - 1].mark
            }
        """)
        vm = Interpreter(lower(checker))
        fn = vm.checker.functions['probe']
        trace = Cell(0)
        seeds = [{'mark': 41}]

        def run(n, i=0, source=seeds):
            trace.set(0)
            return vm.invoke(fn, {'n': Cell(n), 'i': Cell(i), 'seeds': Cell(source), 'trace': trace})

        for n, at, label in [(0, 1, 'empty snapshot'), (3, 1, 'snapshot'), (3, 3, 'partial fill')]:
            with self.subTest(stage=label):
                copies = 0

                def fail_copy(value):
                    nonlocal copies
                    if value == {'mark': 41}:
                        copies += 1
                        if copies == at:
                            raise MemoryError('injected record copy failure')
                    return deepcopy(value)

                with patch('crank_lang.interpreter.runtime.copy.deepcopy', fail_copy):
                    self.assertEqual(run(n), OUT_OF_MEMORY)
                self.assertEqual((trace.get(), copies, vm.live), (12, at, 0))
                self.assertEqual(seeds, [{'mark': 41}])
                self.assertEqual(run(1), Result(41))
                self.assertEqual(vm.live, 0)

        with self.assertRaises(Fault) as caught:
            run(2**64 - 1, i=1)
        self.assertEqual(caught.exception.diagnostic.code, 'R004')
        self.assertEqual((trace.get(), vm.live), (12, 0))

        class FailingInput(list):
            def __getitem__(self, index):
                raise MemoryError('operand evaluation')

        with self.assertRaisesRegex(MemoryError, 'operand evaluation'):
            run(0, source=FailingInput(seeds))
        self.assertEqual((trace.get(), vm.live), (12, 0))
        self.assertEqual(run(1), Result(41))

    def test_interpreter_clone_copy_failure_preserves_source(self):
        checker = self.checked("""
            import "base:mem"
            error Error { include mem.Error }
            type Row { mark: i32 }
            fn duplicate(source: mut Buffer(Row)) -> Error!i32 {
                mut heap = system_allocator()
                let other = try clone(mut heap, source)
                return other[1].mark
            }
            fn probe() -> Error!i32 {
                mut heap = system_allocator()
                mut source = try buffer.fill(mut heap, 2, Row {mark: 31})
                source[1].mark = 42
                let v = duplicate(mut source) catch 7
                assert_equal(live_allocations(), 1)
                return source[0].mark + source[1].mark + v
            }
        """)
        vm = Interpreter(lower(checker))

        def fail_clone(value):
            if value == [{'mark': 31}, {'mark': 42}]:
                raise MemoryError('injected clone backing copy failure')
            return deepcopy(value)

        with patch('crank_lang.interpreter.runtime.copy.deepcopy', fail_clone):
            self.assertEqual(vm.run('probe'), Result(80))
        self.assertEqual(vm.live, 0)
        self.assertEqual(vm.run('probe'), Result(115))
        self.assertEqual(vm.live, 0)

    def test_growth_failure_keeps_original_and_reuses_space(self):
        checker = self.checked("""
            import "base:mem"
            error Error { include mem.Error }
            type Pair { key: i64, data: [2]i32 }
            fn duplicate(a: mut Buffer(Pair)) -> Error!i32 {
                mut heap = system_allocator()
                mut b = try clone(mut heap, a)
                b[0].data[0] = 77
                return b[0].data[0]
            }
            fn attempt(n: usize) -> Error!i32 {
                mut heap = system_allocator()
                let seed = Pair {key: 12345, data: [2]i32 {12,34}}
                mut a = try buffer.fill(mut heap, n, seed)
                let v = duplicate(mut a) catch 3
                assert_equal(live_allocations(), 1)
                assert_equal(a[n - 1].key, 12345)
                return v + a[0].data[0]
            }
            export extern "C" fn value(n: usize) -> i32 {
                let res = attempt(n) catch 2
                assert_equal(live_allocations(), 0)
                return res
            }
        """)
        # A two-page maximum leaves less than a full page of usable heap.
        # Hit real growth failures well below the 64 MiB request check.
        declare_memory = Module.declare_memory
        def bounded(module, min_pages, max_pages=None, export=None):
            return declare_memory(module, min_pages, 2, export)
        vectors = [(5000, 2), (2600, 15), (4, 89)] * 4
        with patch.object(Module, 'declare_memory', bounded):
            actual = self.direct(checker, [('value', [str(n)]) for n, _ in vectors])
        self.assertEqual(actual, [{'value': str(v)} for _, v in vectors])
