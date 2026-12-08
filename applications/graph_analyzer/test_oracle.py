import unittest
from .oracle import analyze, syntax_error

class OracleTests(unittest.TestCase):
    def test_duplicates_and_disconnected_self_edge(self):
        self.assertEqual(analyze(b"a -> b\na -> b\nb -> c\nx -> x\n"), (4, 3, True))
    def test_acyclic_crlf_and_blank_lines(self):
        self.assertEqual(analyze(b"\r\na -> b\r\n\r\nb -> c"), (3, 2, False))
    def test_exact_bad_byte_offsets(self):
        self.assertEqual(syntax_error(b"a -> b\n! -> c\n"), 7)
        self.assertEqual(syntax_error(b"a - b"), 3)
        self.assertEqual(syntax_error(b"a -> b\r!"), 6)
    def test_input_limit(self):
        self.assertEqual(syntax_error(b" " * 1_048_577), 1_048_576)

if __name__ == "__main__": unittest.main()
