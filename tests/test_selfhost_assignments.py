"""Assignment, mutable local and call statement parity for the Crank drivers."""
import unittest

from crank_lang.frontend.frontend import ASSIGNMENTS
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class AssignmentTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_driver_setup_through_first_loop(self):
        for file in ('driver.crk', 'parser-driver.crk'):
            with self.subTest(file=file):
                source = (parser.ROOT / 'selfhost' / file).read_text()
                prefix = source[:source.index('for ')]
                self.assert_matches_frontend(prefix + '}' * (prefix.count('{') - prefix.count('}')),
                                             steps=500000)

    def test_driver_reporting_block(self):
        driver = (parser.ROOT / 'selfhost' / 'parser-driver.crk').read_text()
        start = driver.index('mut code_name:')
        end = driver.index('if result.error_span_direct', start)
        self.assert_matches_frontend('fn report(){' + driver[start:end] +
                                     'print("ERR", code_name, result.error_token) }', steps=500000)

    def test_all_assignment_operators_and_both_binding_modes(self):
        updates = ' '.join('rows[i].n ' + op + ' x + 1;' for op in sorted(ASSIGNMENTS))
        self.assert_matches_frontend('fn f(){ mut x:u32 = 2 let i = 0 ' + updates +
                                     ' while x > 0 { x -= 1 } report(x) }', steps=500000)

    def test_statement_tokens_and_string_escapes(self):
        self.assert_matches_frontend('fn f(){ mut name = "a\\nt" name // lhs\r\n = "b"; '
                                     '(output)(name); let done = true return done }')

    def test_bad_assignments_and_bindings(self):
        for body in ('mut = 0', 'mut error = 0', 'mut x:i32 0', 'a = }', 'a[x] += ;',
                     'x = 0b2', r'mut msg = "bad\q"'):
            source = 'fn f(){ ' + body + ' }'
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))
