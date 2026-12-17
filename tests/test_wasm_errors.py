"""Independent error-union, static-string and main-output differential checks."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Interpreter, Result
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
RUNNER = r'''
import {readFile} from 'node:fs/promises';
const {instantiate} = await import(process.argv[1]);
const [directory, casesJSON, mode] = process.argv.slice(2);
const bytes = await readFile(directory + '/module.wasm');
if (!WebAssembly.validate(bytes)) throw new Error('invalid Wasm binary');
const manifest = JSON.parse(await readFile(directory + '/module.json', 'utf8'));
let output = [];
const create = () => instantiate(bytes, text => output.push(text));
let instance = await create();
function normalize(value, type) {
  if (type === 'void') return null;
  if (type === 'u64' || type === 'usize') return String(BigInt.asUintN(64, value));
  if (type === 'u32') return String(value >>> 0);
  if (type === 'f32' || type === 'f64') {
    if (Number.isNaN(value)) return 'nan';
    const bytes = Buffer.alloc(type === 'f32' ? 4 : 8);
    if (type === 'f32') bytes.writeFloatBE(value); else bytes.writeDoubleBE(value);
    return bytes.toString('hex');
  }
  return String(value);
}
const results = [];
for (const [name, args] of JSON.parse(casesJSON)) {
  if (mode === 'fresh') instance = await create();
  output = [];
  const spec = manifest[name];
  if (!spec) throw new Error('missing export: ' + name);
  const values = args.map((value, i) => ['i64', 'u64', 'usize'].includes(spec.params[i])
    ? BigInt(value) : Number(value));
  let result;
  try { result = {value: normalize(instance.exports[spec.symbol](...values), spec.return)}; }
  catch (error) {
    if (!(error instanceof WebAssembly.RuntimeError)) throw error;
    result = {trap: true};
  }
  results.push({...result, output});
}
console.log(JSON.stringify(results));
'''


class WasmErrorTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate

    def execute(self, directory, cases, fresh=False):
        if not scalar.NODE:
            self.skipTest('Node is not installed')
        result = subprocess.run(
            [scalar.NODE, '--input-type=module', '-e', RUNNER,
             (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), str(directory), json.dumps(cases),
             'fresh' if fresh else 'reuse'],
            capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def differential(self, checker, cases, fresh=False):
        from crank_lang.backends.c.backend import build
        data, manifest = self.generate(checker)
        with tempfile.TemporaryDirectory() as temp:
            direct = Path(temp) / 'direct'
            direct.mkdir()
            (direct / 'module.wasm').write_bytes(data)
            (direct / 'module.json').write_text(json.dumps(manifest))
            actual = self.execute(direct, cases, fresh)
            if not scalar.CLANG:
                self.skipTest('Clang is not installed for differential execution')
            reference = Path(temp) / 'clang'
            build(checker, reference, target='wasm')
            self.assertEqual(actual, self.execute(reference, cases, fresh), f'cases: {cases}')
        return actual

    def values(self, checker, cases, expected):
        self.assertEqual(self.differential(checker, cases),
                         [{'value': str(value), 'output': []} for value in expected])

    def test_browser_example_and_interpreter(self):
        checker = self.checked((ROOT / 'examples/direct-errors.crk').read_text())
        typed = lower(checker)
        vm = Interpreter(typed)
        self.assertEqual(vm.run(), Result())
        for test in typed.tests:
            vm.test(test)
        cases = [('recover', ['4']), ('recover', ['-1']), ('aggregate', ['4']),
                 ('aggregate', ['-1']), ('lazy', []), ('repeated', ['3000']),
                 ('strings', []), ('__run', [])]
        expected = [{'value': str(v), 'output': []} for v in (8, 99, 17, 15, 2, 9000, 1, 0)]
        cases += [(f'__test_{i}', []) for i in range(len(typed.tests))]
        expected += [{'value': None, 'output': []} for _ in typed.tests]
        self.assertEqual(self.differential(checker, cases), expected)
        self.assertEqual(self.generate(checker), self.generate(typed))

    def test_error_adaptation_fixture(self):
        checker = self.checked((ROOT / 'tests/pass/error-adaptation.crk').read_text())
        typed = lower(checker)
        vm = Interpreter(typed, limit=10000)
        self.assertIsNone(vm.run())
        self.assertEqual(len(typed.tests), 1)
        vm.test(typed.tests[0])
        self.assertEqual(self.differential(checker, [('__run', []), ('__test_0', [])]),
                         [{'value': '0', 'output': []}, {'value': None, 'output': []}])

    def test_implicit_success_wrapping_every_value_boundary(self):
        source = '''
        error Error { Bad = "bad" }
        type Box { result: Error!i32 }
        enum Choice { Empty, Value(Error!i32) }
        fn accept(value: Error!i32) -> i32 { return value catch 99 }
        fn returned() -> Error!i32 { return 7 }
        fn rejected() -> Error!i32 { fail Error.Bad }
        export extern "C" fn value() -> i32 {
            let bound: Error!i32 = 1
            mut assigned: Error!i32 = rejected()
            assigned = 2
            let array = [2]Error!i32 {3, rejected()}
            let box = Box {result: 4}
            let choice = Choice.Value(5)
            mut selected = 0
            match choice { Choice.Empty { assert(false) } Choice.Value(v) { selected = v catch 99 } }
            return (bound catch 99) + (assigned catch 99) + (array[0] catch 99) +
                (array[1] catch 8) + (box.result catch 99) + selected + accept(6) + (returned() catch 99)
        }
        '''
        checker = self.checked(source)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 36)
        self.values(checker, [('value', [])], [36])

    def test_nested_error_unions_and_plain_value_comparison(self):
        source = '''
        error Error { Failed }
        fn nested() -> Error!Error!i32 { return 7 }
        fn parameter(value: Error!Error!i32) -> i32 { return (value catch 8) catch 9 }
        export extern "C" fn value() -> i32 {
            let inner: Error!i32 = 7
            let outer: Error!Error!i32 = 7
            assert(inner == 7)
            assert(inner != 8)
            assert(outer == 7)
            return ((nested() catch 8) catch 9) + ((outer catch 8) catch 9) + parameter(7)
        }
        '''
        checker = self.checked(source)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 21)
        self.values(checker, [('value', [])], [21])

    def test_propagation_across_differently_sized_payloads(self):
        source = '''
        error Error { Small = "small", Unreachable = "unreachable", Large = "large" }
        type Wide { byte: u8, values: [8]i64, real: f64 }
        fn small() -> Error!u8 { fail Error.Small }
        fn wide() -> Error!Wide { let ignored = try small() fail Error.Unreachable }
        fn back() -> Error!i32 { let ignored = try wide() return 7 }
        fn voided() -> Error!void { let ignored = try back() return }
        fn wide_fail() -> Error!Wide { fail Error.Large }
        fn tiny() -> Error!u8 { let ignored = try wide_fail() return 1 }
        fn expected_small() -> Error!i32 { fail Error.Small }
        fn expected_large() -> Error!u8 { fail Error.Large }
        export extern "C" fn value() -> i32 {
            let expected: Error!i32 = expected_small()
            assert(back() == expected)
            let tiny_expected: Error!u8 = expected_large()
            assert(tiny() == tiny_expected)
            mut count = 0
            voided() catch increment(mut count)
            return (back() catch 42) + count
        }
        fn increment(count: mut i32) { count += 1 }
        '''
        checker = self.checked(source)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 43)
        self.values(checker, [('value', [])], [43])

    def test_supported_nonowning_payload_types(self):
        source = """
        error Error { Missing = "missing" }
        enum Choice { Empty, Values([2]i32) }
        fn message(ok: bool) -> Error!str { if ok { return "hé" } fail Error.Missing }
        fn choice() -> Error!Choice { return Choice.Values([2]i32 {4,5}) }
        fn truth() -> Error!bool { return true }
        fn wide() -> Error!u64 { return 18446744073709551615 }
        fn floating() -> Error!f64 { return -0.0 }
        fn number() -> Error!u8 { return 255 }
        export extern "C" fn value() -> i32 {
            assert_equal((message(true) catch "fallback").len, 3)
            assert((message(false) catch "fallback") == "fallback")
            assert(truth() catch false)
            assert_equal((number() catch 0), 255)
            let selected = choice() catch Choice.Empty
            match selected {
                Choice.Empty { return 0 }
                Choice.Values(v) { return v[0] + v[1] }
            }
        }
        export extern "C" fn unsigned_value() -> u64 { return wide() catch 0 }
        export extern "C" fn zero() -> f64 { return floating() catch 1.0 }
        """
        checker = self.checked(source)
        vm = Interpreter(lower(checker))
        self.assertEqual(vm.run('value'), 9)
        self.assertEqual(vm.run('unsigned_value'), 18446744073709551615)
        self.assertEqual(self.differential(checker,
                         [('value', []), ('unsigned_value', []), ('zero', [])]),
                         [{'value': '9', 'output': []},
                          {'value': '18446744073709551615', 'output': []},
                          {'value': '8000000000000000', 'output': []}])

    def test_try_suppresses_later_arguments_fields_and_conditions(self):
        source = '''
        error Error { Stop = "stop", Condition = "condition" }
        type Pair { first: i32, second: i32 }
        fn tick(count: mut i32) -> i32 { count += 1 return count }
        fn stop() -> Error!i32 { fail Error.Stop }
        fn stop_bool() -> Error!bool { fail Error.Condition }
        fn combine(a: i32, b: i32, c: i32) -> i32 { return a + b + c }
        fn args(count: mut i32) -> Error!i32 { return combine(tick(mut count), try stop(), tick(mut count)) }
        fn fields(count: mut i32) -> Error!Pair {
            return Pair {second: try stop(), first: tick(mut count)}
        }
        fn condition(count: mut i32) -> Error!i32 {
            if try stop_bool() { tick(mut count) }
            return tick(mut count)
        }
        fn loop_condition(count: mut i32) -> Error!i32 {
            while try stop_bool() { tick(mut count) }
            return tick(mut count)
        }
        export extern "C" fn value() -> i32 {
            mut count = 0
            assert_equal((args(mut count) catch 99), 99)
            assert_equal(count, 1)
            let ignored = fields(mut count) catch Pair {first: 0, second: 0}
            assert_equal((condition(mut count) catch 99), 99)
            assert_equal((loop_condition(mut count) catch 99), 99)
            return count
        }
        '''
        checker = self.checked(source)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 1)
        self.values(checker, [('value', [])], [1])

    def test_lazy_nested_and_void_catches(self):
        source = '''
        error Error { Bad = "bad", Void = "void" }
        fn ok() -> Error!i32 { return 4 }
        fn bad() -> Error!i32 { fail Error.Bad }
        fn tick(count: mut i32) -> i32 { count += 1 return 8 }
        fn mark(count: mut i32) { count += 10 }
        fn fine() -> Error!void { return }
        fn failed() -> Error!void { fail Error.Void }
        export extern "C" fn value() -> i32 {
            mut count = 0
            assert_equal((ok() catch tick(mut count)), 4)
            assert_equal((bad() catch (ok() catch tick(mut count))), 4)
            assert_equal(count, 0)
            assert_equal((bad() catch (bad() catch tick(mut count))), 8)
            fine() catch mark(mut count)
            failed() catch mark(mut count)
            return count
        }
        '''
        checker = self.checked(source)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 11)
        self.values(checker, [('value', [])], [11])

    def test_error_equality_uses_only_active_branch(self):
        source = '''
        error Error { Accented = "hé", Different = "different" }
        type Pair { byte: u8, real: f64 }
        fn success(number: f64) -> Error!Pair { return Pair {byte: 7, real: number} }
        export extern "C" fn same(number: f64) -> bool { return success(number) == success(number) }
        fn failure(cause: Error) -> Error!Pair { fail cause }
        export extern "C" fn failed(number: f64) -> bool {
            mut left: Error!Pair = success(number)
            left = failure(Error.Accented)
            let right: Error!Pair = failure(Error.Accented)
            assert(left == right)
            let other: Error!Pair = failure(Error.Different)
            assert(left != other)
            assert(left != success(number))
            return left == right
        }
        '''
        self.values(self.checked(source), [('same', ['1.5']), ('same', ['NaN']),
                                           ('failed', ['NaN'])], [1, 0, 1])

    def test_static_strings_utf8_nul_and_lengths(self):
        source = r'''
        fn identity(value: str) -> str { return value }
        export extern "C" fn value() -> usize {
            let text = identity("hé\u0000🙂")
            assert(text == "hé\u0000🙂")
            assert(text != "hé\u0000🙃")
            assert("" == identity(""))
            assert("\u0000x" != "\u0000y")
            return text.len
        }
        '''
        checker = self.checked(source)
        self.assertEqual(Interpreter(lower(checker)).run('value'), 8)
        self.values(checker, [('value', [])], [8])

    def test_error_main_status_and_exact_output_fresh_and_reused(self):
        cases = [
            ('error Error { Failed }\nfn main() -> Error!void { return }', '0', []),
            ('error Error { Failed }\nfn main() -> Error!i32 { return 7 }', '7', []),
            ('error Error { HU0000 = "hé\\u0000🙂" }\nfn main() -> Error!void { fail Error.HU0000 }', '1', ['hé\0🙂', '\n']),
            ('error Error { E = "" }\nfn main() -> Error!i32 { fail Error.E }', '1', ['', '\n']),
            # A variant is a constant code; a computed value is read.
            ('error Error { TooBig = "too big" }\nfn parse(x: i32) -> Error!i32 { if x > 2 { fail Error.TooBig }  return x }\n'
             'fn main() -> Error!i32 { let a = try parse(2)  return try parse(a + 1) }', '1', ['too big', '\n']),
            ('error Error { Other, Computed = "computed" }\nfn boom(e: Error) -> Error!i32 { fail e }\n'
             'fn main() -> Error!i32 { return try boom(Error.Computed) }', '1', ['computed', '\n']),
        ]
        for source, status, output in cases:
            with self.subTest(source=source):
                checker = self.checked(source)
                result = Interpreter(lower(checker)).run()
                self.assertIsInstance(result, Result)
                texts = [v.attrs['message'] for v in checker.records['Error'].children]
                error = None if result.error is None else texts[result.error.tag - 1]
                self.assertEqual(error, ''.join(output[:-1]) if output else None)
                for fresh in (False, True):
                    actual = self.differential(checker, [('__run', [])] * 4, fresh)
                    self.assertEqual(actual, [{'value': status, 'output': output}] * 4)

    def test_catch_does_not_intercept_arithmetic_or_bounds_traps(self):
        source = '''
        error Error { Failed }
        fn divide(value: i32) -> Error!i32 { return 1 / value }
        fn index_at(value: usize) -> Error!i32 { let a = [2]i32 {7,8} return a[value] }
        export extern "C" fn division(value: i32) -> i32 { return divide(value) catch 99 }
        export extern "C" fn indexed(value: usize) -> i32 { return index_at(value) catch 99 }
        '''
        actual = self.differential(self.checked(source),
                                  [('division', ['0']), ('division', ['1']),
                                   ('indexed', ['2']), ('indexed', ['0'])])
        self.assertEqual(actual, [{'trap': True, 'output': []}, {'value': '1', 'output': []},
                                  {'trap': True, 'output': []}, {'value': '7', 'output': []}])

    def test_internal_error_returns_restore_frames(self):
        initializer = ','.join(['1'] * 128)
        source = f'''
        error Error {{ Bottom = "bottom" }}
        fn descend(depth: i32) -> Error!i32 {{
            let local = [128]i32 {{{initializer}}}
            if depth == 0 {{ fail Error.Bottom }}
            let result = try descend(depth - 1)
            return result + local[0]
        }}
        export extern "C" fn repeated(count: i32) -> i32 {{
            mut total = 0
            mut i = 0
            while i < count {{ total += descend(8) catch 3 i += 1 }}
            return total
        }}
        '''
        # A single export call executes thousands of internal error unwinds;
        # resetting the stack only in export wrappers cannot make this pass.
        self.values(self.checked(source), [('repeated', ['1500'])] * 3, [4500] * 3)

    def test_static_data_above_stack_does_not_overlap_frames(self):
        message = 'x' * 70000 + 'é\0🙂'
        encoded = json.dumps(message, ensure_ascii=False)
        source = f'''
        error Error {{ Long = {encoded} }}
        fn text() -> str {{ return {encoded} }}
        fn use_frame() -> i32 {{ let a = [8]i32 {{1,2,3,4,5,6,7,8}} return a[7] }}
        export extern "C" fn value() -> usize {{
            let before = text()
            mut i = 0
            while i < 1000 {{ assert_equal(use_frame(), 8) i += 1 }}
            assert(before == text())
            return before.len
        }}
        fn main() -> Error!void {{ fail Error.Long }}
        '''
        checker = self.checked(source)
        self.assertEqual(Interpreter(lower(checker)).run('value'), len(message.encode('utf-8')))
        actual = self.differential(checker, [('value', []), ('__run', []), ('value', [])])
        self.assertEqual(actual, [{'value': str(len(message.encode('utf-8'))), 'output': []},
                                  {'value': '1', 'output': [message, '\n']},
                                  {'value': str(len(message.encode('utf-8'))), 'output': []}])


if __name__ == '__main__':
    unittest.main()
