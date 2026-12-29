import unittest
from .oracle import analyze, syntax_error

class OracleTests(unittest.TestCase):
    def test_duplicates_and_disconnected_self_edge(self):
        self.assertEqual(analyze(b"a -> b\na -> b\nb -> c\nx -> x\n"), (4, 3, True))
    def test_acyclic_crlf_and_blank_lines(self):
        self.assertEqual(analyze(b"\r\na -> b\r\n\r\nb -> c"), (3, 2, False))
    def test_fanout_exceeds_old_node_and_edge_limits(self):
        edges = b"".join(f"root->leaf{i}\n".encode() for i in range(1500))
        data = edges + b"other->leaf0\n" + edges
        self.assertEqual(analyze(data), (1502, 1501, False))
        self.assertEqual(analyze(data + b"leaf0->root"), (1502, 1502, True))

    def test_exact_bad_byte_offsets(self):
        self.assertEqual(syntax_error(b"a -> b\n! -> c\n"), 7)
        self.assertEqual(syntax_error(b"a - b"), 3)
        self.assertEqual(syntax_error(b"a -> b\r!"), 6)
    def test_input_limit(self):
        data = b" " * 1_048_577
        self.assertEqual(syntax_error(data), 1_048_576)
        with self.assertRaisesRegex(ValueError, "input exceeds 1048576 bytes"):
            analyze(data)

if __name__ == "__main__": unittest.main()
