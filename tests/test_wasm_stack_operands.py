"""Operands kept on the Wasm stack preserve order, snapshots, traps and cleanup.

The Direct emitter leaves call arguments, binary operands, constructor fields,
assignment values and scalar results on the operand stack instead of capturing
each one in a local. Every program here is run by the interpreter, by the
Clang Wasm backend and by the Direct backend, which must all agree.
"""
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from crank_lang.backends.direct_wasm.wasm_binary import OP, const, local_get
from crank_lang.backends.direct_wasm.wasm_code import decode, LOCAL_SET, LOCAL_TEE

PRELUDE = '''
import "base:mem"
error Error { include mem.Error, No = "no" }
type Pair { a: i32, b: i32 }
type Wide { head: Pair, items: [3]i32 }
fn digit(trace: mut i32, d: i32) -> i32 { trace = trace * 10 + d return d }
fn mark(trace: mut i32, d: i32) { trace = trace * 10 + d }
fn three(a: i32, b: i32, c: i32) -> i32 { return a * 100 + b * 10 + c }
fn bump(x: mut i32) -> i32 { x += 1 return x }
'''


class StackOperandTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct

    def agree(self, source, cases, expected):
        """Interpreter, Clang Wasm and Direct Wasm all produce `expected`.

        None stands for a checked runtime failure: a Fault or a Wasm trap."""
        checker = self.checked(PRELUDE + source)
        typed = lower(checker)
        for (name, args), value in zip(cases, expected, strict=True):
            fn = typed.functions[typed.exports[name]]
            bindings = {p.value: Cell(int(arg)) for p, arg in zip(fn.attrs['params'], args, strict=True)}
            vm = Interpreter(typed, limit=200000)
            if value is None:
                with self.assertRaises((Fault, IndexError), msg=name):
                    vm.invoke(fn, bindings)
            else:
                self.assertEqual(vm.invoke(fn, bindings), value, name)
        wanted = [{'trap': True} if value is None else {'value': str(value)} for value in expected]
        # One case per instance: a trap must not leak state into the next case.
        for case, want in zip(cases, wanted, strict=True):
            self.assertEqual(self.direct(checker, [case]), [want], case)
        if scalar.CLANG and scalar.NODE:
            with tempfile.TemporaryDirectory() as temp:
                build(checker, temp, target='wasm')
                for case, want in zip(cases, wanted, strict=True):
                    self.assertEqual(self.execute(Path(temp), [case]), [want], case)

    def test_operands_run_once_in_source_order(self):
        self.agree('''
        export extern "C" fn call_order() -> i32 {
            mut trace = 0
            let value = three(digit(mut trace, 1), digit(mut trace, 2), digit(mut trace, 3))
            return trace * 1000 + value
        }
        export extern "C" fn binary_order() -> i32 {
            mut trace = 0
            let value = digit(mut trace, 4) - digit(mut trace, 1) * digit(mut trace, 2)
            return trace * 10 + value
        }
        export extern "C" fn constructor_order() -> i32 {
            mut trace = 0
            let built = Pair {b: digit(mut trace, 1), a: digit(mut trace, 2)}
            let items = [3]i32 {digit(mut trace, 3), digit(mut trace, 4), digit(mut trace, 5)}
            return trace * 100 + built.a * 10 + built.b + items[0] + items[2]
        }
        export extern "C" fn store_order() -> i32 {
            mut trace = 0
            mut items = [3]i32 {0, 0, 0}
            items[digit(mut trace, 1)] = digit(mut trace, 2) * 7
            items[digit(mut trace, 2)] += digit(mut trace, 1) + items[1]
            return trace * 1000 + items[1] * 10 + items[2]
        }
        ''', [('call_order', []), ('binary_order', []), ('constructor_order', []), ('store_order', [])],
            [123123, 4122, 1234529, 1221155])

    def test_earlier_operands_are_snapshots(self):
        self.agree('''
        fn replace(p: mut Pair) -> i32 { p = Pair {a: 70, b: 80} return 9 }
        fn first(p: Pair, ignored: i32) -> i32 { return p.a }
        export extern "C" fn scalar_argument() -> i32 {
            mut x = 1
            return three(x, bump(mut x), x)
        }
        export extern "C" fn aggregate_argument() -> i32 {
            mut p = Pair {a: 1, b: 2}
            let before = first(p, replace(mut p))
            return before * 100 + p.a
        }
        export extern "C" fn compound() -> i32 {
            mut x = 5
            x += x * 2
            x = x - 3
            mut y = 1
            y += bump(mut y) * 10
            return x * 100 + y
        }
        export extern "C" fn left_operand() -> i32 {
            mut y = 3
            return y * 100 + bump(mut y) * 10 + y
        }
        ''', [('scalar_argument', []), ('aggregate_argument', []), ('compound', []), ('left_operand', [])],
            [122, 170, 1221, 344])

    def test_values_built_from_their_own_destination(self):
        self.agree('''
        fn swapped(p: Pair) -> Pair { return Pair {a: p.b, b: p.a} }
        export extern "C" fn self_assignment() -> i32 {
            mut p = Pair {a: 1, b: 2}
            p = Pair {a: p.b, b: p.a}
            p = swapped(swapped(swapped(p)))
            mut w = Wide {head: p, items: [3]i32 {7, 8, 9}}
            w = Wide {head: Pair {a: w.items[2], b: w.head.a},
                      items: [3]i32 {w.items[1], w.head.b, w.items[0]}}
            w.items[w.head.b] = w.items[0] + w.items[2]
            return w.head.a * 10000 + w.head.b * 1000 + w.items[0] * 100 + w.items[1] + w.items[2]
        }
        export extern "C" fn loop_reuse() -> i32 {
            mut p = Pair {a: 0, b: 1}
            mut i = 0
            while i < 10 {
                p = Pair {a: p.b, b: p.a + p.b}
                i += 1
            }
            return p.a
        }
        fn sum(values: []i32) -> i32 {
            mut total = 0
            for value in values { total = total * 10 + value }
            return total
        }
        export extern "C" fn views() -> i32 {
            mut items = [4]i32 {1, 2, 3, 4}
            let middle = sum(items[1..3])
            items[0] = sum(items[2..4])
            return middle * 1000 + sum(items[0..2])
        }
        ''', [('self_assignment', []), ('loop_reuse', []), ('views', [])], [91822, 55, 23342])

    def test_traps_and_their_order(self):
        source = '''
        export extern "C" fn load(i: i32) -> i32 {
            let items = [4]i32 {1, 2, 3, 4}
            return items[i]
        }
        export extern "C" fn store(i: i32) -> i32 {
            mut items = [4]i32 {1, 2, 3, 4}
            items[i] = 9
            items[i] += 1
            return items[i]
        }
        export extern "C" fn window(low: i32, high: i32) -> i32 {
            let items = [4]i32 {1, 2, 3, 4}
            let part = items[low..high]
            return part.len as i32
        }
        export extern "C" fn argument(x: i32) -> i32 {
            mut trace = 0
            return three(digit(mut trace, 1), x + digit(mut trace, 1), trace)
        }
        export extern "C" fn narrowing(x: i32) -> i32 {
            mut small: u8 = 250
            small += x as u8
            return small as i32
        }
        '''
        cases = [('load', ['-1']), ('load', ['0']), ('load', ['3']), ('load', ['4']),
                 ('store', ['-1']), ('store', ['2']), ('store', ['4']),
                 ('window', ['1', '3']), ('window', ['3', '1']), ('window', ['-1', '2']), ('window', ['2', '5']),
                 ('argument', ['5']), ('argument', ['2147483647']),
                 ('narrowing', ['5']), ('narrowing', ['6']), ('narrowing', ['-1'])]
        self.agree(source, cases, [None, 1, 4, None, None, 10, None, 2, None, None, None,
                                   171, None, 255, None, None])

    def test_early_exit_with_operands_pending(self):
        self.agree('''
        fn fails(trace: mut i32) -> Error!i32 { trace = trace * 10 + 9 fail Error.No }
        fn passes(trace: mut i32) -> Error!i32 { trace = trace * 10 + 8 return 5 }
        fn inner(trace: mut i32, ok: bool) -> Error!i32 {
            defer mark(mut trace, 7)
            if ok { return three(digit(mut trace, 1), try passes(mut trace), digit(mut trace, 2)) }
            return three(digit(mut trace, 1), try fails(mut trace), digit(mut trace, 2))
        }
        export extern "C" fn propagate() -> i32 {
            mut trace = 0
            let value = inner(mut trace, false) catch -1
            return trace * 10 + value + 1
        }
        export extern "C" fn complete() -> i32 {
            mut trace = 0
            let value = inner(mut trace, true) catch -1
            return trace * 1000 + value
        }
        fn late(x: mut i32) -> i32 {
            defer mark(mut x, 4)
            return x + bump(mut x)
        }
        export extern "C" fn result_before_cleanup() -> i32 {
            mut x = 1
            let value = late(mut x)
            return x * 100 + value
        }
        ''', [('propagate', []), ('complete', []), ('result_before_cleanup', [])], [1970, 1827152, 2403])

    def test_slice_cursor_visits_every_empty_record_and_zero_length_array(self):
        self.agree('''
        type Empty {}
        fn count(records: []Empty, arrays: [][0]Empty) -> i32 {
            mut visits = 0
            for record in records { visits += 1 }
            for array in arrays { visits += 10 }
            return visits
        }
        export extern "C" fn probe() -> i32 {
            let records = [3]Empty {repeat Empty {}}
            let arrays = [2][0]Empty {repeat [0]Empty {}}
            return count(records, arrays)
        }
        ''', [('probe', [])], [23])

    def test_slice_cursor_steps_after_cleanup_and_labelled_continue(self):
        self.agree('''
        type Entry { tag: u8, value: i32 }
        fn walk_entries(rows: []Entry, skip: []u8) -> i32 {
            mut log = 0
            outer: for row in rows {
                defer mark(mut log, row.value + 4)
                for byte in skip {
                    if byte == row.tag { continue outer }
                    if row.tag == 4 { break outer }
                }
                mark(mut log, row.value)
            }
            return log
        }
        export extern "C" fn probe(n: usize) -> i32 {
            let rows = [6]Entry {
                Entry {tag: 0, value: 9}, Entry {tag: 1, value: 1},
                Entry {tag: 2, value: 2}, Entry {tag: 3, value: 3},
                Entry {tag: 4, value: 4}, Entry {tag: 5, value: 5}
            }
            let skip = [2]u8 {8, 2}
            return walk_entries(rows[1..n], skip)
        }
        ''', [('probe', [str(n)]) for n in (1, 2, 4, 6, 7)], [0, 15, 15637, 156378, None])

    def test_owners_passed_through_stacked_operands(self):
        self.agree('''
        fn sum(bytes: []u8) -> i32 {
            mut total = 0
            for byte in bytes { total += byte as i32 }
            return total
        }
        fn filled(count: usize, value: u8) -> Error!Buffer(u8) { mut heap = system_allocator() return try buffer.fill(mut heap, count, value) }
        fn length(bytes: Buffer(u8), extra: i32) -> i32 { return (bytes.len as i32) * 10 + extra }
        fn measure(fail_second: bool) -> Error!i32 {
            mut heap = system_allocator()
            mut first = try buffer.fill(mut heap, 3, 2 as u8)
            if fail_second { return three(sum(view(first)), try fails(), 1) }
            let value = three(sum(view(first)), length(try filled(4, 1 as u8), 2), sum(view(first)))
            return value + length(move first, 5)
        }
        fn fails() -> Error!i32 { fail Error.No }
        export extern "C" fn owners() -> i32 {
            let value = measure(false) catch -1
            assert(live_allocations() == 0)
            let failed = measure(true) catch -1
            assert(live_allocations() == 0)
            return value * 10 + failed + 1
        }
        ''', [('owners', [])], [10610])


class StackOperandShapeTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked

    def bodies(self, source, **options):
        # Shapes are those of each function as emitted, before call expansion.
        backend = DirectWasmBackend(self.checked(source), **{"inline_calls": False, **options})
        recorded, define = {}, backend.module.define_function

        def record(index, locals_, code):
            recorded[index] = (tuple(locals_), decode(code))
            return define(index, locals_, code)
        backend.module.define_function = record
        backend.generate()
        return {name: recorded[index] for name, index in backend.functions.items()}

    def writes(self, instructions):
        return [immediate for op, immediate, _ in instructions if op in (LOCAL_SET, LOCAL_TEE)]

    def test_slice_stride_is_scaled_once_before_the_loop(self):
        _, instructions = self.bodies('''
        export extern "C" fn fold(data: []u32) -> u32 {
            mut bits: u32 = 0
            for value in data { bits = bits | value }
            return bits
        }
        ''')['fold']
        ops = [raw[:1] for _, _, raw in instructions]
        loop = ops.index(OP["loop"])
        self.assertIn(OP["i32.mul"], ops[:loop])
        self.assertIn(OP["br_if"], ops[:loop])  # empty slice
        self.assertNotIn(OP["i32.mul"], ops[loop:])
        self.assertNotIn(OP["i64.mul"], ops[loop:])
        self.assertNotIn(OP["block"], ops[loop:])  # no continue target
        # The cursor is an address: it is stepped and compared as i32, unwrapped.
        self.assertIn(OP["i32.ne"], ops[loop:])
        self.assertNotIn(OP["i64.ne"], ops[loop:])
        self.assertNotIn(OP["i32.wrap_i64"], ops[loop:])

    def test_literal_overflow_checks_need_no_division(self):
        bodies = self.bodies('''
        export extern "C" fn right(x: u64) -> u64 { return x * 10 }
        export extern "C" fn left(x: i64) -> i64 { return -3 * x }
        export extern "C" fn update(x: usize) -> usize { mut y = x y *= 31 return y }
        ''')
        for name in ("left", "right", "update"):
            locals_, instructions = bodies[name]
            ops = [raw for _, _, raw in instructions]
            self.assertEqual(locals_, (), name)
            self.assertNotIn(OP["i64.div_u"], ops)
            self.assertEqual(ops.count(OP["i64.mul"]), 1)
            self.assertEqual(ops.count(OP["i64.gt_u"]), 1)

    def test_scalar_expressions_use_no_temporaries(self):
        source = '''
        fn fold(digest: u64, value: u64) -> u64 { return (digest * 131 + value) % 2147483647 }
        fn step(a: i32, b: i32) -> i32 { mut x = a x += fold(1, 2) as i32 x = x * b return x }
        export extern "C" fn run(a: i32, b: i32) -> i32 { return step(a, b) + step(b, a) }
        '''
        # A check expanded in place reads its operands more than once. Only a
        # computed operand is spilled: constants and parameters are read again.
        # Every check in a function shares one set of locals.
        locals_, instructions = self.bodies(source)['fold']
        self.assertEqual(locals_, ('i64', 'i64'))
        self.assertLessEqual(set(self.writes(instructions)), {2, 3})
        # With the checks out of line the operands never leave the stack.
        bodies = self.bodies(source, inline_numeric=False)
        for name in ('fold', 'run'):
            locals_, instructions = bodies[name]
            self.assertEqual(locals_, (), name)
            self.assertEqual(self.writes(instructions), [], name)
        locals_, instructions = bodies['step']
        self.assertEqual(locals_, ())
        # Both updates stay on the stack, including the result of fold.
        prefix = b''.join(raw for _, _, raw in instructions[:3])
        self.assertEqual(prefix, local_get(0) + const(1, 'i64') + const(2, 'i64'))
        self.assertEqual(self.writes(instructions), [])

    def test_aggregate_calls_and_fields_use_no_temporaries(self):
        bodies = self.bodies(PRELUDE + '''
        fn pick(p: Pair, i: i32) -> i32 { return three(p.a, p.b, i) }
        fn build(a: i32, b: i32) -> Pair { return Pair {a: b, b: a} }
        export extern "C" fn run(a: i32, b: i32) -> i32 { return pick(build(a, b), three(a, b, a)) }
        ''')
        for name in ('pick', 'build', 'run'):
            locals_, instructions = bodies[name]
            # Only run needs the frame pointer and saved stack pointer.
            expected = ('i32', 'i32') if name == 'run' else ()
            self.assertEqual(locals_, expected, name)
            self.assertLessEqual(len(self.writes(instructions)), len(expected), name)


if __name__ == '__main__':
    unittest.main()
