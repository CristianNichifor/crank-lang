"""Field alignment and C record source projection."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class AlignmentTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_alignment_declarations(self):
        for name in ('field-alignment', 'field-alignment-heap'):
            with self.subTest(name=name):
                source = (parser.ROOT / 'tests/pass' / (name + '.crk')).read_text()
                self.assert_matches_frontend(source[:source.index('fn ')])

    def test_layout_flags_and_contextual_fields(self):
        self.assert_matches_frontend(
            'type R { private align(0X4_0) align: mut [4]u8, align(1) x:bool, private align: u32 } '
            'pub extern "C" type C { align(0B100) word: mut u32 } '
            'pub(package) extern "C" type Handle; extern "C" type Empty {} '
            'context Named { align: u8 }')

    def test_first_alignment_fault(self):
        failures = [p.read_text() for p in (parser.ROOT / 'tests/reject').glob('field-alignment-*.crk')]
        failures.extend('type R { align(' + literal + ') x:u8 }' for literal in
                        ('0', '08', '0xG', '1.0', 'N', '0b2', '1' * 40))
        failures.extend(('type R { align(4 x:u8 }', 'extern "C" type T { private x: u8 }',
                         'extern "X" type T {}', 'extern "C" type T { align(3) x:u8 }'))
        for source in failures:
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (tokens.index(token), token.start, token.end, token.line, token.col))
