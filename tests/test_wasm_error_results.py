"""Private error-result writes must capture the active payload before unwinding."""
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
from crank_lang.backends.direct_wasm.wasm_binary import memory_copy
import test_wasm_errors as errors


class ErrorResultTests(unittest.TestCase):
    checked = errors.WasmErrorTests.checked
    generate = errors.WasmErrorTests.generate
    execute = errors.WasmErrorTests.execute
    differential = errors.WasmErrorTests.differential

    def test_scalar_success_and_failure_interleaved(self):
        # Exports unwrap private results. Observe all bits of a successful
        # payload, then reuse the same instance and sret sites after failure.
        vectors = [
            ('bool', 'true', '1', 'false', '0'),
            ('u8', '255', '255', '0', '0'),
            ('i32', '-2147483648', '-2147483648', '1', '1'),
            ('u32', '4294967295', '4294967295', '1', '1'),
            ('i64', '-9223372036854775808', '-9223372036854775808', '1', '1'),
            ('u64', '18446744073709551615', '18446744073709551615', '1', '1'),
            ('usize', '4294967297', '4294967297', '1', '1'),
            ('f32', '-0.0', '80000000', '1.0', '3f800000'),
            ('f64', '-0.0', '8000000000000000', '1.0', '3ff0000000000000'),
        ]
        source, cases, expected = ['error Error { Bad = "bad" }'], [], []
        for ty, value, bits, fallback, fallback_bits in vectors:
            source.append(f'''
                fn get_{ty}(reject: bool) -> Error!{ty} {{
                    if reject {{ fail Error.Bad }}
                    return {value}
                }}
                export extern "C" fn read_{ty}(reject: bool) -> {ty} {{
                    return get_{ty}(reject) catch {fallback}
                }}
                test "{ty} success and failure" {{
                    assert_equal(read_{ty}(false), {value})
                    assert_equal(read_{ty}(true), {fallback})
                }}
            ''')
            for arg, result in [('0', bits), ('1', fallback_bits), ('0', bits)]:
                cases.append(('read_' + ty, [arg]))
                expected.append({'value': result, 'output': []})
        checker = self.checked(' '.join(source))
        vm = Interpreter(lower(checker))
        for test in vm.checker.tests:
            vm.test(test)
        self.assertEqual(self.differential(checker, cases), expected)

    def test_reference_result_travels_as_internal_result(self):
        # E!mut V and E!ref V carry an i32 address: the code returns, the
        # address goes through the result global, no result slot in memory.
        from crank_lang.backends.direct_wasm.wasm_abi import internal_result
        from crank_lang.frontend.frontend import Ty
        self.assertTrue(internal_result(Ty('error', Ty('ref', Ty('i32')))))
        checker = self.checked('''
            error Error { Bad = "bad" }
            type Pair { a: i32, b: i32 }
            fn pick(p: mut Pair, second: bool, reject: bool) -> Error!mut i32 {
                if reject { fail Error.Bad }
                if second { return mut p.b }
                return mut p.a
            }
            export extern "C" fn bump(second: bool, reject: bool) -> i32 {
                mut p = Pair { a: 1, b: 10 }
                let slot = mut pick(mut p, second, reject) catch { return -1 }
                slot += 5
                return p.a * 100 + p.b
            }
        ''')
        cases = [('bump', ['0', '0']), ('bump', ['1', '0']), ('bump', ['0', '1']), ('bump', ['1', '0'])]
        self.assertEqual(self.differential(checker, cases),
                         [{'value': value, 'output': []} for value in ('610', '115', '-1', '115')])

    def test_void_nested_errors_and_deferred_return_capture(self):
        checker = self.checked('''
            error Error { Bad = "bad", Inner = "inner", Outer = "outer" }
            context Counter { value: mut i32 }
            fn inc(n: mut i32) { n += 1 }
            fn voided(mode: i32, n: mut i32) -> Error!void {
                defer inc(mut n)
                if mode == 0 { return }
                if mode == 1 { return inc(mut n) }
                fail Error.Bad
            }
            fn amount(c: Counter) -> i32 { return c.value }
            fn finish(n: mut i32) using Counter { context.value = 90 n = 80 }
            fn captured(context: i64, n: mut i32) -> Error!i32 using Counter {
                defer finish(mut n)
                return n + amount(context)
            }
            fn inner() -> Error!i32 { fail Error.Inner }
            fn nested(mode: i32) -> Error!Error!i32 {
                if mode == 0 { return 7 }
                if mode == 1 { return inner() }
                fail Error.Outer
            }
            export extern "C" fn check() -> i32 {
                mut n = 0
                voided(0, mut n) catch assert(false)
                voided(1, mut n) catch assert(false)
                voided(2, mut n) catch inc(mut n)
                assert_equal(n, 5)
                let a = (nested(0) catch 2) catch 9
                let b = (nested(1) catch 2) catch 9
                let c = (nested(2) catch 2) catch 9
                assert_equal(a * 100 + b * 10 + c, 792)
                with Counter = Counter {value: 11} {
                    let before = captured(0, mut n) catch 0
                    return before * 10000 + n * 100 + amount(context)
                }
            }
        ''')
        self.assertEqual(Interpreter(lower(checker)).run('check'), 168090)
        self.assertEqual(self.differential(checker, [('check', [])] * 8),
                         [{'value': '168090', 'output': []}] * 8)

    def test_recursive_propagation_preserves_error_bytes_through_cleanup(self):
        message = 'é' * 170 + '\0🦊'
        checker = self.checked(r'''
            error Error { Other = "other", Long = "MESSAGE" }
            fn distract() -> Error!usize { fail Error.Other }
            fn cleanup(trace: mut i32) {
                let v = distract() catch 3
                trace += v as i32
            }
            fn cause(trace: mut i32) -> Error { trace += 1 return Error.Long }
            fn descend(depth: i32, trace: mut i32) -> Error!i64 {
                defer cleanup(mut trace)
                if depth == 0 { fail cause(mut trace) }
                return try descend(depth - 1, mut trace)
            }
            fn forward(trace: mut i32) -> Error!i64 { return descend(4, mut trace) }
            export extern "C" fn check() -> i32 {
                mut trace = 0
                let v = forward(mut trace) catch -4
                return trace * 10 + (v as i32)
            }
            fn main() -> Error!void {
                mut trace = 0
                let v = try forward(mut trace)
                return
            }
        '''.replace('MESSAGE', message.replace('\0', r'\u0000')))
        vm = Interpreter(lower(checker))
        self.assertEqual(vm.run('check'), 156)
        code = vm.run().error.tag
        self.assertEqual(checker.records['Error'].children[code - 1].attrs['message'], message)
        cases = [('__run', []), ('check', [])] * 6
        expected = [{'value': '1', 'output': [message, '\n']}, {'value': '156', 'output': []}]
        self.assertEqual(self.differential(checker, cases), expected * 6)

    def test_deferred_calls_do_not_replace_internal_result(self):
        # Cleanup calls functions that publish their own value and message.
        checker = self.checked(r'''
            error Error { Noise = "noise", Real = "real" }
            fn noisy(reject: bool) -> Error!i32 {
                if reject { fail Error.Noise }
                return 99
            }
            fn finish(visits: mut i32) {
                let a = noisy(true)
                let b = noisy(false)
                if a == b { visits += 100 }
                visits += 10
            }
            fn inner(flag: bool, visits: mut i32) -> Error!i32 {
                defer finish(mut visits)
                if flag { fail Error.Real }
                return 7
            }
            fn outer(flag: bool, visits: mut i32) -> Error!i32 {
                defer finish(mut visits)
                let v = try inner(flag, mut visits)
                return v + 1
            }
            fn expected(flag: bool) -> Error!i32 {
                if flag { fail Error.Real }
                return 8
            }
            export extern "C" fn probe(flag: bool) -> i32 {
                mut visits = 0
                let actual = outer(flag, mut visits)
                assert(actual == expected(flag))
                return visits
            }
        ''')
        vm = Interpreter(lower(checker))
        for flag in (False, True):
            self.assertEqual(vm.invoke(vm.checker.functions['probe'], {'flag': Cell(flag)}), 20)
        cases = [('probe', ['0']), ('probe', ['1'])] * 4
        self.assertEqual(self.differential(checker, cases), [{'value': '20', 'output': []}] * len(cases))

    def test_failure_during_cause_evaluation_returns_once(self):
        checker = self.checked(r'''
            error Error { Inner = "inner\u0000é", Outer = "outer\u0000é" }
            fn cause(reject: bool, visits: mut i32) -> Error!Error {
                visits += 1
                if reject { fail Error.Inner }
                return Error.Outer
            }
            fn finish(visits: mut i32) { visits += 10 }
            fn reject_value(flag: bool, visits: mut i32) -> Error!i32 {
                defer finish(mut visits)
                fail try cause(flag, mut visits)
            }
            fn expected(flag: bool) -> Error!i32 {
                if flag { fail Error.Inner }
                fail Error.Outer
            }
            export extern "C" fn probe(flag: bool) -> i32 {
                mut visits = 0
                let actual = reject_value(flag, mut visits)
                assert(actual == expected(flag))
                return visits
            }
        ''')
        vm = Interpreter(lower(checker))
        for flag in (False, True):
            self.assertEqual(vm.invoke(vm.checker.functions['probe'], {'flag': Cell(flag)}), 11)
        cases = [('probe', ['0']), ('probe', ['1'])] * 4
        self.assertEqual(self.differential(checker, cases), [{'value': '11', 'output': []}] * len(cases))

    def test_ownership_branches_and_trap_recovery(self):
        checker = self.checked('''
            import "base:mem"
            error Error { include mem.Error, Branch = "branch" }
            fn observe(a: []u8, trace: mut i32) {
                assert_equal(live_allocations(), 1)
                trace += a[0] as i32
            }
            fn inspect(mode: i32, trace: mut i32) -> Error!i32 {
                mut heap = system_allocator()
                mut a = try buffer(u8, mut heap, 1)
                defer observe(a, mut trace)
                a[0] = 4
                mut n = 0
                while n < 2 {
                    n += 1
                    if n == 1 { continue }
                    if mode == 0 { break }
                    if mode == 1 { fail Error.Branch }
                    return a[0] as i32
                }
                return n
            }
            export extern "C" fn owner(mode: i32) -> i32 {
                mut trace = 0
                let n = inspect(mode, mut trace) catch 7
                assert_equal(live_allocations(), 0)
                return trace * 10 + n
            }
            fn checked_divisor(n: i32) -> Error!i32 { return 9 / n }
            export extern "C" fn divide(n: i32) -> i32 { return checked_divisor(n) catch 70 }
        ''')
        vm = Interpreter(lower(checker))
        for mode, value in enumerate((42, 47, 44)):
            self.assertEqual(vm.invoke(vm.checker.functions['owner'], {'mode': Cell(mode)}), value)
        with self.assertRaises(Fault):
            vm.invoke(vm.checker.functions['divide'], {'n': Cell(0)})
        cases = [('owner', ['0']), ('divide', ['0']), ('owner', ['1']), ('owner', ['2']), ('divide', ['3'])]
        expected = [{'value': '42'}, {'trap': True}, {'value': '47'}, {'value': '44'}, {'value': '3'}]
        self.assertEqual(self.differential(checker, cases * 8), [dict(x, output=[]) for x in expected] * 8)

    def test_plain_success_avoids_error_temporary_and_union_copy(self):
        checker = self.checked('error Error { Failed }\nfn success(n: i64) -> Error!i64 { return n }')
        generate = MemoryEmitter.generate
        bodies = {}
        def record(emitter):
            code = generate(emitter)
            bodies[emitter.fn.value] = emitter.frame_size, code
            return code
        with patch.object(MemoryEmitter, 'generate', record):
            self.generate(checker)
        frame_bytes, code = bodies['success']
        self.assertEqual(frame_bytes, 0)
        self.assertNotIn(memory_copy(), code)
