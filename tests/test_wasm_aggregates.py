"""Independent Stage 2 value, place, bounds, and stack differential checks."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from frontend import Fault
from ir import lower
from runtime import Cell, Interpreter, view_of
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]


class WasmAggregateTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct
    differential = scalar.DirectWasmTests.differential

    def assert_values(self, source, cases, values):
        checker = self.checked(source)
        expected = [{'trap': True} if value is None else {'value': str(value)} for value in values]
        self.assertEqual(self.differential(checker, cases), expected)

    def test_browser_example_and_interpreter(self):
        checker = self.checked((ROOT / 'examples/direct-aggregates.uni').read_text())
        typed = lower(checker)
        vm = Interpreter(typed, limit=200000)
        for test in typed.tests:
            vm.test(test)
        self.assertIsNone(vm.run())
        cases = [('nested_values', []), ('snapshots', []), ('choices', []),
                 ('repeated', ['1000']), ('views', []), ('empty_values', []), ('__run', [])]
        expected = [{'value': str(value)} for value in (18, 34, 16, 29000, 7, 1, 0)]
        cases += [(f'__test_{i}', []) for i in range(len(typed.tests))]
        expected += [{'value': None} for _ in typed.tests]
        self.assertEqual(self.differential(checker, cases), expected)
        self.assertEqual(self.generate(checker), self.generate(typed))

    def test_nested_padding_float_bits_and_value_returns(self):
        source = '''
        type Cell { byte: u8, real: f64, small: f32, count: i32 }
        type Row { flag: u8, cells: [2]Cell, tail: u8 }
        fn make(n: i32) -> Row {
            return Row {flag: 255, cells: [2]Cell {
                Cell {byte: 254, real: -0.0, small: 1.5, count: n},
                Cell {byte: 253, real: 2.25, small: -0.0, count: n + 1}}, tail: 252}
        }
        fn copy(value: Row) -> Row { return value }
        fn alter(value: Row) -> Row { mut result = value result.cells[0].count = 99 return result }
        export fn value() -> i32 {
            let original = make(7)
            let result = alter(copy(original))
            assert_eq(original.cells[0].count, 7)
            assert_eq(result.cells[0].count, 99)
            assert_eq(original.cells[1].real, 2.25)
            assert_eq(original.cells[0].small, 1.5)
            return (result.flag as i32) + (result.tail as i32) + (result.cells[1].byte as i32)
        }
        export fn zero64() -> f64 { let row = copy(make(1)) return row.cells[0].real }
        export fn zero32() -> f32 { let row = copy(make(1)) return row.cells[1].small }
        '''
        self.assertEqual(self.differential(self.checked(source),
                         [('value', []), ('zero64', []), ('zero32', [])]),
                         [{'value': '760'}, {'value': '8000000000000000'}, {'value': '80000000'}])

    def test_argument_and_compound_assignment_snapshots(self):
        source = '''
        type Box { values: [2]i32 }
        fn mutate(box: mut Box) -> i32 { box.values[0] = 100 return 1 }
        fn read(box: Box, ignored: i32) -> i32 { return box.values[0] }
        fn array_read(values: [2]i32, ignored: i32) -> i32 { return values[0] }
        fn next_index(count: mut i32) -> usize { count += 1 return 0 }
        fn rhs(box: mut Box, count: mut i32) -> i32 {
            count += 10 box.values[0] = 100 return 2
        }
        export fn value() -> i32 {
            mut box = Box {values: [2]i32 {3,4}}
            let a = read(box, mutate(mut box))
            box.values[0] = 5
            let b = array_read(box.values, mutate(mut box))
            box.values[0] = 3
            mut count = 0
            box.values[next_index(mut count)] += rhs(mut box, mut count)
            assert_eq(count, 11)
            assert_eq(box.values[0], 5)
            assert_eq(box.values[1], 4)
            return a * 100 + b * 10 + box.values[0]
        }
        '''
        self.assert_values(source, [('value', [])], [355])

    def test_constructor_field_order_and_equality_snapshots(self):
        source = """
        type Build { a: i32, b: i32, before: [2]i32 }
        fn mutate(values: mut [2]i32) -> i32 { values[0] = 9 return 1 }
        fn replace(values: mut [2]i32) -> [2]i32 { values[0] = 9 return values }
        export fn construction() -> i32 {
            mut values = [2]i32 {3,4}
            let built = Build {before: values, b: mutate(mut values), a: values[0]}
            return built.a * 100 + built.b * 10 + built.before[0]
        }
        export fn equality() -> bool {
            mut values = [2]i32 {3,4}
            let equal = values == replace(mut values)
            assert_eq(values[0], 9)
            return equal
        }
        """
        checker = self.checked(source)
        vm = Interpreter(lower(checker))
        self.assertEqual(vm.run('construction'), 913)
        self.assertFalse(vm.run('equality'))
        self.assertEqual(self.differential(checker, [('construction', []), ('equality', [])]),
                         [{'value': '913'}, {'value': '0'}])

    def test_readonly_for_snapshot_and_mutable_backing(self):
        source = """
        export fn value() -> i32 {
            mut values = [3]i32 {1,2,3}
            mut total = 0
            mut index = 0
            for value in values {
                if index == 0 { values[1] = 99 }
                total += value
                index += 1
            }
            assert_eq(total, 6)
            assert_eq(values[1], 99)
            for mut value in values { value += 1 }
            assert(values == [3]i32 {2,100,4})
            return total * 1000 + values[1]
        }
        """
        checker = self.checked(source)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 6100)
        self.assertEqual(self.differential(checker, [('value', [])]), [{'value': '6100'}])

    def test_layout_larger_than_memory32_is_rejected(self):
        from direct_wasm import DirectWasmBackend
        checker = self.checked('fn unused(value: [1048576][1048576]i32) {} '
                               'export fn value() -> i32 { return 42 }')
        for program in (checker, lower(checker)):
            with self.subTest(input=type(program).__name__):
                with self.assertRaises(Fault) as caught:
                    DirectWasmBackend(program).generate()
                self.assertEqual(caught.exception.diagnostic.code, 'W001')

    def test_nested_mutable_places_and_empty_values(self):
        source = '''
        type Empty {}
        type Box { empty: Empty, values: [2][2]i32 }
        fn bump(value: mut i32) { value += 7 }
        fn change(value: mut [2]i32) { bump(mut value[1]) }
        fn empty(value: Empty) -> Empty { return value }
        fn nothing(value: [0]i32) -> [0]i32 { return value }
        export fn value() -> i32 {
            mut box = Box {empty: Empty {}, values: [2][2]i32 {[2]i32 {1,2}, [2]i32 {3,4}}}
            change(mut box.values[1])
            assert(box.empty == empty(Empty {}))
            assert(nothing([0]i32 {}) == [0]i32 {})
            assert_eq(nothing([0]i32 {}).len, 0)
            return box.values[1][1] + box.values[0][1]
        }
        '''
        self.assert_values(source, [('value', [])], [13])

    def test_enum_matching_and_only_active_payload_equality(self):
        source = '''
        type Payload { byte: u8, value: f64 }
        enum Choice { Empty, Number(i32), Data(Payload), Values([2]i32) }
        enum Outer { None, Inner(Choice) }
        fn select(count: mut i32) -> Choice { count += 1 return Choice.Number(count) }
        fn score(choice: Choice) -> i32 {
            match choice {
                Choice.Empty { return 0 }
                Choice.Number(n) { return n }
                Choice.Data(p) { return p.byte as i32 }
                Choice.Values(v) { return v[0] + v[1] }
            }
        }
        export fn value() -> i32 {
            mut a = Choice.Data(Payload {byte: 255, value: 123.5})
            mut b = Choice.Values([2]i32 {99,88})
            a = Choice.Empty() b = Choice.Empty()
            assert(a == b)
            assert(Outer.Inner(a) == Outer.Inner(b))
            assert(a != Choice.Number(0))
            assert(Choice.Values([2]i32 {1,2}) != Choice.Values([2]i32 {1,3}))
            assert(Choice.Data(Payload {byte: 1, value: -0.0}) == Choice.Data(Payload {byte: 1, value: 0.0}))
            mut count = 0
            match select(mut count) {
                Choice.Empty { assert(false) }
                Choice.Number(n) { assert_eq(n, 1) }
                Choice.Data(_) { assert(false) }
                Choice.Values(_) { assert(false) }
            }
            assert_eq(count, 1)
            mut state = Choice.Number(8)
            match state {
                Choice.Empty { assert(false) }
                Choice.Number(n) { state = Choice.Empty() assert_eq(n, 8) }
                Choice.Data(_) { assert(false) }
                Choice.Values(_) { assert(false) }
            }
            return score(a) + score(Choice.Number(7)) +
                score(Choice.Data(Payload {byte: 5, value: 1.0})) + score(Choice.Values([2]i32 {2,3}))
        }
        '''
        self.assert_values(source, [('value', [])], [17])

    def test_mutable_slice_descriptor_fixture(self):
        path = ROOT / 'tests/pass/mutable-slice-descriptors.uni'
        checker = self.checked(path.read_text())
        typed = lower(checker)
        self.assertEqual(len(typed.tests), 1)
        vm = Interpreter(typed, limit=10000)
        self.assertIsNone(vm.run())
        vm.test(typed.tests[0])
        self.assertEqual(self.differential(checker, [('__run', []), ('__test_0', [])]),
                         [{'value': '0'}, {'value': None}])

    def test_nested_array_view_return_fixture_and_backing_identity(self):
        path = ROOT / 'tests/pass/nested-array-view-return.uni'
        checker = self.checked(path.read_text())
        typed = lower(checker)
        self.assertEqual(len(typed.tests), 1)
        vm = Interpreter(typed, limit=10000)
        self.assertIsNone(vm.run())
        vm.test(typed.tests[0])
        for name in ('first', 'forward'):
            with self.subTest(function=name):
                backing = [[7, 8]]
                result = vm.invoke(typed.functions[name], {'values': Cell(view_of(backing))})
                self.assertIs(result.storage, backing[0])
                self.assertEqual(list(result), [7, 8])
                backing[0][1] = 19
                self.assertEqual(result[1], 19)
        backing = [{'values': [3, 4]}]
        result = vm.invoke(typed.functions['fields'], {'rows': Cell(view_of(backing))})
        self.assertIs(result.storage, backing[0]['values'])
        self.assertEqual(list(result), [3, 4])
        self.assertEqual(self.differential(checker, [('__run', []), ('__test_0', [])]),
                         [{'value': '0'}, {'value': None}])

    def test_active_enum_nan_payload_is_not_equal(self):
        source = """
        enum Value { Empty, Number(f64) }
        export fn same(number: f64) -> bool {
            let value = Value.Number(number)
            return value == value
        }
        export fn different(number: f64) -> bool {
            let value = Value.Number(number)
            return value != value
        }
        export fn cleared(number: f64) -> bool {
            mut value = Value.Number(number)
            value = Value.Empty()
            return value == Value.Empty()
        }
        """
        cases = [('same', ['NaN']), ('different', ['NaN']), ('cleared', ['NaN']),
                 ('same', ['1.5']), ('different', ['1.5'])]
        self.assert_values(source, cases, [0, 1, 1, 1, 0])

    def test_slices_ranges_and_mutable_iteration(self):
        source = '''
        fn middle(values: []i32) -> []i32 { return values[1..4] }
        fn fill(values: mut []i32) { for mut value in values { value += 10 } }
        fn total(values: []i32) -> i32 {
            mut result = 0
            for value in values { if value == 12 { continue } if value == 14 { break } result += value }
            return result
        }
        export fn value() -> i32 {
            mut values = [5]i32 {1,2,3,4,5}
            fill(mut values)
            let view = middle(values)
            let nested = view[1..3]
            assert_eq(nested[0], 13)
            assert_eq(nested.len, 2)
            assert_eq(values[5..5].len, 0)
            return total(values) + total(view)
        }
        '''
        self.assert_values(source, [('value', [])], [37])

    def test_bounds_and_recovery_after_repeated_traps(self):
        source = '''
        export fn read(index: usize) -> i32 { let values = [3]i32 {10,20,30} return values[index] }
        export fn negative(index: i32) -> i32 { let values = [3]i32 {10,20,30} return values[index] }
        export fn store_at(index: usize) -> i32 { mut values = [3]i32 {10,20,30} values[index] = 7 return values[0] }
        export fn empty(index: usize) -> i32 { let values = [0]i32 {} return values[index] }
        export fn span_length(start: usize, end: usize) -> usize {
            let values = [3]i32 {10,20,30} return values[start..end].len
        }
        '''
        cases = [('read', ['2']), ('store_at', ['0']), ('span_length', ['3', '3'])]
        values = [30, 7, 0]
        bad = [('read', ['3']), ('read', ['4294967296']), ('read', ['18446744073709551615']),
               ('negative', ['-1']), ('store_at', ['3']), ('store_at', ['4294967296']),
               ('empty', ['0']), ('span_length', ['0', '4']), ('span_length', ['2', '1']),
               ('span_length', ['0', '4294967296'])]
        # The shared runner keeps one instance across all calls.
        for _ in range(20):
            cases += bad + [('read', ['1'])]
            values += [None] * len(bad) + [20]
        self.assert_values(source, cases, values)

    def test_nested_loop_exits_and_repeated_normal_returns(self):
        source = """
        type Box { values: [4]i32 }
        fn make(n: i32) -> Box {
            let box = Box {values: [4]i32 {1,2,3,4}}
            if n == 0 { return box }
            return make(n - 1)
        }
        export fn sum(count: i32) -> i32 {
            mut total = 0
            mut i = 0
            while i < count {
                i += 1
                let box = make(3)
                mut j = 0
                while j < 4 {
                    j += 1
                    let copy = box
                    if j == 2 { continue }
                    if j == 4 { break }
                    total += copy.values[j - 1]
                }
            }
            return total
        }
        """
        self.assert_values(source, [('sum', ['3000'])] * 8, [12000] * 8)

    def test_fixed_stack_exhaustion_and_export_recovery(self):
        # Unlike language bounds, the 1024..65536 stack budget is specific to
        # this backend. Do not compare its exhaustion point with Clang.
        initializer = ','.join(['1'] * 2048)
        source = f'''
        fn descend(n: i32) -> i32 {{
            let frame = [2048]i32 {{{initializer}}}
            if n == 0 {{ return frame[0] }}
            let result = descend(n - 1)
            return result + frame[1]
        }}
        export fn depth(n: i32) -> i32 {{ return descend(n) }}
        '''
        checker = self.checked(source)
        cases = [('depth', ['0'])]
        expected = [{'value': '1'}]
        for _ in range(12):
            cases += [('depth', ['32']), ('depth', ['0'])]
            expected += [{'trap': True}, {'value': '1'}]
        self.assertEqual(self.direct(checker, cases), expected)

    def test_memory_is_one_page_and_only_emitted_when_needed(self):
        if not scalar.NODE:
            self.skipTest('Node is not installed')
        inspect = '''
        const fs = require('node:fs');
        const module = new WebAssembly.Module(fs.readFileSync(process.argv[1]));
        const instance = new WebAssembly.Instance(module);
        const memory = instance.exports.memory;
        console.log(JSON.stringify({imports: WebAssembly.Module.imports(module).length,
                                    bytes: memory ? memory.buffer.byteLength : 0}));
        '''
        for source, size in [('export fn value() -> i32 { return 42 }', 0),
                             ('export fn value(i: usize) -> i32 { let a = [2]i32 {1,2} return a[i] }', 65536)]:
            with self.subTest(bytes=size), tempfile.TemporaryDirectory() as temp:
                binary, _ = self.generate(self.checked(source))
                path = Path(temp) / 'module.wasm'
                path.write_bytes(binary)
                result = subprocess.run([scalar.NODE, '-e', inspect, path],
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {'imports': 0, 'bytes': size})

    def test_ownership_errors_capabilities_and_defer_still_rejected(self):
        from direct_wasm import DirectWasmBackend
        sources = [
            'fn unused() -> !i32 { return 1 }',
            'fn unused() -> !void { let b = try buffer(u8, 2) return }',
            'type Owner { data: Buffer(u8) } fn unused(value: Owner) {}',
            'context C { x: i32 } fn unused() -> i32 using C { return context.x }',
            'fn noop() {} fn unused() { defer noop() }',
            'fn unused() { if false { print(1) } }',
        ]
        for source in sources:
            with self.subTest(source=source):
                checker = self.checked(source + ' export fn value() -> i32 { return 42 }')
                for program in (checker, lower(checker)):
                    with self.assertRaises(Fault) as caught:
                        DirectWasmBackend(program).generate()
                    self.assertEqual(caught.exception.diagnostic.code, 'W001')


if __name__ == '__main__':
    unittest.main()
