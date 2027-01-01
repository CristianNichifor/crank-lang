"""UTF-8 spelling, decoded sizes and malformed byte escapes."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import ByteSpans, _flat_tree, _python_tree


class StringTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_direct_errors(self):
        source = (parser.ROOT / 'examples/direct-errors.crk').read_text(encoding='utf-8')
        self.assert_matches_frontend(source, steps=3000000)

    def test_decoded_bytes_and_mixed_escapes(self):
        for source in (
            r'fn f(){ print("hé\u0000🙂", "hé\0🙂", "\xC3\xa9", "\x00\x22\x5c", "") }',
            r'fn f(){ print("\\x41\0", "\x5cn\0", "\ud83d\ude42\x21", "\u0061\x62") }',
            r'fn f(){ match x { "é" {} "\xC3\xA9" {} _ {} } }',
            r'error E { A = "hé\0🙂", B = "💡" } test "é" {}',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_invalid_bytes_and_duplicate_decoded_messages(self):
        for source in (
            r'fn f(){ print("é", "\xC3") }',
            r'fn f(){ print("\x80") }',
            r'fn f(){ print("\x0") }',
            r'fn f(){ print("\xGG") }',
            r'fn f(){ print("\u000\x30") }',
            r'fn f(){ print("\ud800\0") }',
            r'fn f(){ match x { "é" {} "\xFF" {} } }',
            r'error E { A = "é", B = "\xC3\xA9" }',
            r'error E { A = "\u0000", B = "\0" }',
        ):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], list(map(int, error[2:]))),
                                 (diagnostic.code, ByteSpans(source)(diagnostic.token)))

    def test_incorrect_decoded_length_is_not_a_match(self):
        source = '"é"'
        output = b'OK 0 1 0\nN 37 0 0 1 10 0 0\n'
        with self.assertRaisesRegex(AssertionError, 'byte length'):
            _flat_tree(source, output)
