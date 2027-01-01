"""Differential tests for the bounded flat-AST self-hosted parser worker."""
from pathlib import Path
import subprocess
import sys
import unittest

from crank_lang.frontend.frontend import lex
from tools.checks.selfhost_trees import _flat_tree, _python_tree


ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / 'selfhost' / 'parser-driver.crk'
FIXTURE = ROOT / 'tests' / 'fixtures' / 'selfhost-parser-input.crk'


class SelfhostParserTests(unittest.TestCase):
    def parse_worker(self, source, timeout=20, backend='interpreter', *, steps=None):
        source_bytes = source if isinstance(source, bytes) else source.encode('utf-8')
        return subprocess.run(
            [sys.executable, str(ROOT / 'crank'), 'run', str(DRIVER),
             '--backend', backend, *(['--steps', str(steps)] if steps else [])],
            input=source_bytes, capture_output=True, cwd=ROOT, timeout=timeout,
        )

    def assert_matches_frontend(self, source, *, steps=None, timeout=20):
        expected, diagnostic = _python_tree(source)
        self.assertIsNone(diagnostic)
        run = self.parse_worker(source, steps=steps, timeout=timeout)
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        actual, error = _flat_tree(source, run.stdout)
        self.assertIsNone(error)
        self.assertEqual(actual, expected)

    def test_supported_scalar_functions_match_canonical_frontend_ast(self):
        for source in (
            FIXTURE.read_text(),
            'fn identity(x:i32)->i32 { return x }',
            'fn calculate(a:i32,b:i64)->i64 { let sum:i64 = a + b * 3 return sum }',
            'fn flags(x:bool)->bool { let y = !x return y }',
            'fn truth()->bool { return true } fn falsity()->bool { return false }',
            'fn numeric()->f64 { let ratio:f64 = 0.5 return ratio + 3e4 / 1.0 }',
            'fn operators(a:i32,b:i32)->bool { return a < b and b != 0 or a == 1 }',
            'fn types(a:i32,b:i64,c:u8,d:u32,e:u64,f:usize,g:f32,h:f64,i:bool,j:str)->void { return }',
            'fn precedence(x:i32)->i32 { return -x + 5 % 2 * 3 }',
            'fn invoke(x:i32)->i32 { return wrap(x + 1, 2) } fn wrap(a:i32,b:i32)->i32 {return a-b}',
            'fn empty()->void { return }',
            'fn empty_next()->void { return\n}',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_bounded_generic_with_a_fallible_callback(self):
        self.assert_matches_frontend(
            'error Read { Negative }\n'
            'type Item { value: i32 }\n'
            'impl Equal for Item from fields\n'
            'fn apply(comptime T: Type, x: T, f: ref fn(T) -> Read!i32) -> Read!i32 '
            'where T: Equal { return try f(x) }\n'
            'fn scale(k: i32) -> Read!i32 { '
            'return try apply(Item, Item { value: k }, fn [copy k](n) { '
            'if n.value < 0 { fail Read.Negative } return n.value * k }) }', steps=500000)

    def test_package_functions_and_task_types(self):
        self.assert_matches_frontend(
            'pub // scope\n (package) fn checked(t: task.Cancel, e: task.Executor) -> task.Error!void {} '
            'pub fn outside() {}')
        for source in ('pub(internal) fn hidden() {}', 'pub(package fn hidden() {}',
                       'fn f(x: task.Other) {}'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_label_closure_and_time_diagnostic_precedence(self):
        self.assert_matches_frontend(
            'fn f(t:time.Clock, at:time.Instant) -> time.Duration { '
            'print("EnvPtr") // closure_env_read\n while true { break; } return value }')
        for source in (
            'fn f() { outer: if ok {} }',
            'fn f() { continue missing += 1 }',
            'fn f() { break label x = 1 }',
            'fn f() { let t: time.Moment = x }',
            'fn f() { let x = buffer.reserve(own fn(i32)->i32, p, 2) }',
            'fn f(){ closure_env_read(1) }',
            'fn f(){ closure_env_address(x) }',
            'fn broken( {} fn g(x: EnvPtr) {}',
            'fn g(x: EnvPtr) { @ }',
        ):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                token = diagnostic.token
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, token.start, token.end, token.line, token.col))

    def test_handler_inside_trait_implementation(self):
        self.assert_matches_frontend(
            'error Read { Missing }\n'
            'trait Count { fn count(self: ref Self) -> Read!i32 }\n'
            'type Entry { value: i32 }\n'
            'fn fetch(x: i32) -> Read!i32 { if x == 0 { fail Read.Missing } return x }\n'
            'impl Count for Entry { fn count(self: ref Entry) -> Read!i32 {\n'
            '    let item = fetch(self.value) catch |why| { fail why }\n'
            '    let values = [3]i32 { repeat item }\n'
            '    return values[0]\n'
            '} }', steps=500000)

    def test_record_handoff_and_recovery_share_one_tree(self):
        self.assert_matches_frontend(
            'error Read { Empty }\n'
            'type Entry { value: u8 }\n'
            'fn first(data: []u8) -> Read!u8 { '
            'if data.len == 0 { fail Read.Empty } '
            'let item = Entry { value: data[0] } '
            'let Entry { value: byte } = move item '
            'return byte }\n'
            'fn fallback(data: []u8) -> u8 { '
            'return first(data) catch { return 0 } }')

    def test_driver_calls_and_slice_parameters_share_one_tree(self):
        self.assert_matches_frontend(
            'module sample\nimport "core:io"\n'
            'error Read { include io.Error }\n'
            'fn count(data: []u8) -> usize { mut n: usize = 0 '
            'while n < data.len and data[n] != 0 { n += 1 } return n }\n'
            'fn drive() -> Read!void using IO { mut heap = system_allocator() '
            'let input = try io.read_all(mut heap) '
            'mut total: usize = 0 total = count(view(input)) '
            'print("bytes", total) return }')

    def test_module_lines_match_frontend_even_for_malformed_names(self):
        for source in (
            'module one',
            '/// doc\r\n  module a . b . c // tail\r\nfn f() {}',
            'module\nmodule // empty again\nmodule a..\nmodule .foo.',
            'fn f() {} module a fn g() {}\nmodule "two words"',
            'module 0xbadX',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_import_lines_match_frontend_without_resolving_modules(self):
        for source in (
            'module demo\r\nimport shapes . { area, Point } // tail\r\nfn f() {}',
            'import "core:host" as core_host\nimport "base:mem"',
            'import\nimport // empty again\nimport a..{broken',
            'fn f() {} import a fn g() {}\nimport "missing:path"',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_mixed_declarations_keep_nested_edges_in_source_order(self):
        self.assert_matches_frontend(
            'module sample\nimport shapes.{height}\nimport "core:bytes" as b\n'
            'pub type Span { private start: u16, count: mut u32 }\n'
            'fn limit(n:i32)->i32 { if n < 0 { return 0 } else { '
            'while n > 1 { let x = height(n) return x } } return n }\n'
            'type Flags { ready: bool }')

    def test_error_declarations_and_slice_expressions_share_one_tree(self):
        self.assert_matches_frontend(
            'module sample\r\nimport "core:io"\r\n'
            'pub error Input { include io.Error, Empty = "empty input" }\r\n'
            'fn remaining(text:str, at:usize)->usize { let data = view(text) '
            'if at < data.len and data[at] != 0 { return data[at..].len } '
            'return data[0..0].len }\r\n'
            'error Other { include Input, Missing }')

    def test_exported_ref_signature_keeps_error_and_capability_with_the_right_function(self):
        self.assert_matches_frontend(
            'module sample\r\nimport "core:io"\r\nimport "core:owned_list"\r\n'
            'pub type Item { size: usize }\r\n'
            'pub type Records { items: owned_list.List(Item) }\r\n'
            'error Read { include io.Error, Missing }\r\n'
            'export fn get(rows: ref Records, i: usize) -> Read!Item using IO { '
            'return rows.items[i] }\r\n'
            'fn size(item: ref Item) -> usize { return item.size }')

    def test_narrow_scalars_and_number_spellings_match_frontend(self):
        self.assert_matches_frontend(
            "fn low(n:i8)->i8 { let signed:i8 = -128 return signed }\r\n"
            "fn word(m:i16)->i16 { let min:i16 = -0x8000 return min }\r\n"
            "fn high(k:u16)->u16 { let mask:u16 = 0xFfFF return mask + 0b110 }")
        self.assert_matches_frontend(
            r"fn bytes()->u8 { return pick('A', '\x7F', '\n', '\0', '\\', '\'') }")
        self.assert_matches_frontend(
            "fn large()->u64 { return 0x" + "F" * 24 + " }")

    def test_first_syntax_error_matches_frontend_token_span(self):
        for source in ('fn broken(x:i32 -> i32 { return x }',
                       'fn broken()->i32 { return (1 + ) }',
                       'fn broken()->i32 { return x } trailing',
                       'fn broken()->f64 { return 1e+ }',
                       'fn broken(x:i32 -> i32 { return 1e+ }',
                       'fn broken(x:i8 -> i8 { return 0b2 }',
                       'fn broken()->u16 {\r\n return 0x }',
                       'fn broken()->i16 { return -0x7_F }',
                       'fn broken()->u16 { return 0b102 }',
                       'module a\r\n  .b',
                       'module a.@bad',
                       'import a.{\r\n   item}',
                       'import a.@bad',
                       'module x\nfn f(',
                       'fn broken()->i8 { return 0X7F }',
                       'fn broken()->u16 { return 0B10 }',
                       r"fn broken()->u8 { return '\q' }",
                       "fn broken()->i8 { return 'xy' }"):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                code, token_index, start, end, line, col = error
                self.assertEqual(code, diagnostic.code)
                lossless, _ = lex(source)
                expected_token_index = next(
                    index for index, token in enumerate(lossless)
                    if (token.start, token.end) == (diagnostic.token.start, diagnostic.token.end)
                )
                self.assertEqual(int(token_index), expected_token_index)
                self.assertEqual((int(start), int(end), int(line), int(col)),
                                 (diagnostic.token.start, diagnostic.token.end,
                                  diagnostic.token.line, diagnostic.token.col))

    def test_unsupported_declarations_statements_and_owned_cleanup_are_explicit(self):
        cases = (
            ('import a.{f}\nerror Parse { include Other(i8) }', '('),
            ('fn mutable()->i32 { mut x:void = 1 return x }', 'void'),
            ('fn borrowed(x:ref []Buffer(own u8))->void { return }', 'own'),
            ('fn call()->i32 { work() break outer }', 'outer'),
            ('fn call_then_let()->i32 { work() let value = 1 continue outer }', 'outer'),
        )
        for source, unsupported in cases:
            with self.subTest(source=source):
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
                _, error = _flat_tree(source, run.stdout)
                self.assertIsNotNone(error)
                self.assertEqual(error[0], 'E900')
                self.assertEqual((int(error[2]), int(error[3])),
                                 (source.rindex(unsupported), source.rindex(unsupported) + len(unsupported)))

    def test_parameter_and_argument_limits_point_to_first_excess_item(self):
        parameters = ','.join(['x:i8'] * 256)
        arguments = ','.join(['1'] * 256)
        for prefix, extra, suffix in (
            ('fn f(' + parameters, 'overflow:i16', ') {}'),
            ('fn f()->u16 { return g(' + arguments, '0xFF', ') }'),
        ):
            with self.subTest(extra=extra):
                self.assert_matches_frontend(prefix + suffix, steps=2000000, timeout=60)
                source = prefix + ',' + extra + suffix
                run = self.parse_worker(source, steps=2000000, timeout=60)
                self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], 'E004')
                start = len(prefix) + 1
                self.assertEqual(tuple(map(int, error[2:])),
                                 (start, start + len(extra.split(':')[0]), 1, start + 1))

    def test_recursion_depth_budget_is_enforced(self):
        self.assert_matches_frontend('fn nested()->i32 { return ' + ('(' * 20) + '1' + (')' * 20) + ' }')
        deep = 'fn deep()->i32 { return ' + '(' * 66 + '1' + ')' * 66 + ' }'
        run = self.parse_worker(deep)
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        _, error = _flat_tree(deep, run.stdout)
        self.assertIsNotNone(error)
        self.assertEqual(error[0], 'E003')
        self.assertEqual((int(error[2]), int(error[3])),
                         (deep.index('(') + 40, deep.index('(') + 41))

    def test_flat_node_edge_budgets_are_enforced(self):
        expression = '+'.join(['1'] * 32770)
        large = 'fn large()->i32 { return ' + expression + ' }'
        self.assertLess(len(large), 1024 * 1024)
        # The linear source stays below the parser's 1 MiB cap but its lexer
        # work exceeds the interpreter CLI's default step budget. Native here
        # exercises the same parser worker without that unrelated VM limit.
        run = self.parse_worker(large, timeout=25, backend='native')
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        _, error = _flat_tree(large, run.stdout)
        self.assertIsNotNone(error)
        self.assertEqual(error[0], 'E004')

    def test_utf8_comment_failure_points_to_first_invalid_byte(self):
        for prefix, suffix, line, col in (
            ('// é–💡 ', b'\xe2\x82', 1, 8),
            ('// café\nfn ', b'\xc3', 2, 4),
            ('// café\n"// é ', b'\xc3"', 2, 7),
            ('"é🙂" ', b'\xc3', 1, 6),
        ):
            with self.subTest(prefix=prefix):
                start = len(prefix.encode())
                run = self.parse_worker(prefix.encode() + suffix)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                error = run.stdout.split()
                self.assertEqual(error[:2], [b'ERR', b'E001'])
                self.assertEqual(tuple(map(int, error[3:])), (start, start + 1, line, col))

    def test_non_ascii_digits_report_one_bad_token(self):
        for suffix in ('', '-after', '-fraction', '-exponent'):
            source = (ROOT / 'tests/reject' / ('number-other-digits' + suffix + '.crk')).read_text()
            with self.subTest(source=source):
                tokens, diagnostics = lex(source)
                token = diagnostics[0].token
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], 'E001')
                self.assertEqual(tuple(map(int, error[1:])), (
                    tokens.index(token), len(source[:token.start].encode()), len(source[:token.end].encode()),
                    token.line, token.col))

    def test_non_ascii_input_distinguishes_bad_scalar_from_invalid_byte(self):
        source = b'fn bad()->i32 { return \xc3\xa9 }'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        error = run.stdout.decode('ascii').splitlines()[0].split()
        self.assertEqual(error[:2], ['ERR', 'E001'])
        start, end, line, col = map(int, error[3:7])
        first = source.index(b'\xc3')
        self.assertEqual((start, end, line, col), (first, first + 2, 1, first + 1))
        malformed_then_non_ascii = b'fn bad()->i32 { return 1e+ \xc3 }'
        run = self.parse_worker(malformed_then_non_ascii)
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        later_error = run.stdout.decode('ascii').splitlines()[0].split()
        bad_byte = malformed_then_non_ascii.index(b'\xc3')
        self.assertEqual(later_error[:2], ['ERR', 'E001'])
        self.assertEqual(tuple(map(int, later_error[3:7])),
                         (bad_byte, bad_byte + 1, 1, bad_byte + 1))


if __name__ == '__main__':
    unittest.main()
