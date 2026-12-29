"""Focused differential checks against the actual Crank interpreter entrypoint."""
from io import BytesIO
from pathlib import Path
import unittest
import crank
from applications.graph_analyzer.oracle import analyze, syntax_error

SOURCE = Path("applications/graph_analyzer/main.crk").read_text()

class DifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _, ast, _, checker, diagnostics = crank.load("applications/graph_analyzer/main.crk")
        cls.compiled = (ast, checker, diagnostics)

    def from_reader(self, read):
        return crank.evaluate(SOURCE, compiled=self.compiled, input_reader=read, steps=20_000_000)

    def crank(self, data):
        return self.from_reader(BytesIO(data).read)

    def test_valid_and_malformed_inputs_match_oracle(self):
        cases = [b"", b"a -> b\n", b"a -> b\na -> b\nb -> c\nx -> x\n",
                 b"\r\na\t->\tb\r\nb->c", b"! -> a\n", b"a - b", b"a -> b\r!"]
        for data in cases:
            with self.subTest(data=data):
                result = self.crank(data)
                bad = syntax_error(data)
                if bad is not None:
                    expected, status = f"error: invalid syntax at byte {bad}\n", 1
                else:
                    nodes, edges, cycle = analyze(data)
                    expected, status = f"nodes {nodes} edges {edges} cycle {str(cycle).lower()}\n", 0
                self.assertEqual(result["stdout"], expected)
                self.assertEqual(result["exit_code"], status)
                self.assertTrue(result["ok"] == (status == 0))

    def test_fanout_and_shared_targets_after_index_growth(self):
        edges = b"".join(f"root->n{i}\n".encode() for i in range(48))
        graph = edges + b"other->n0\n" + edges
        for data in (graph, graph + b"n0->root\nn0->root"):
            with self.subTest(cyclic=data != graph):
                nodes, count, cycle = analyze(data)
                result = self.crank(data)
                self.assertEqual(result["stdout"], f"nodes {nodes} edges {count} cycle {str(cycle).lower()}\n")
                self.assertEqual(result["exit_code"], 0)
                self.assertFalse(result["diagnostics"])

    def test_large_deep_graph_with_late_cycle_and_duplicate_edges(self):
        count = 1300
        data = b"".join(f"n{i} -> n{i + 1}\n".encode() for i in range(count))
        data += f"n{count} -> n0\nn0 -> n1\n".encode()
        result = self.crank(data)
        self.assertEqual(result["stdout"], f"nodes {count + 1} edges {count + 1} cycle true\n")
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["diagnostics"])

    def test_short_reads_leave_room_and_preserve_split_tokens(self):
        data = BytesIO(b"a -> b\r\nb -> a")
        requests = []

        def read(size):
            requests.append(size)
            return data.read(min(size, 2))

        result = self.from_reader(read)
        self.assertEqual(result["stdout"], "nodes 2 edges 2 cycle true\n")
        self.assertEqual(result["exit_code"], 0)
        self.assertLessEqual(requests[0], 4096)
        self.assertEqual(requests[1], requests[0] - 2)

    def test_growth_preserves_a_split_arrow(self):
        result = self.crank(b" " * 4094 + b"a->a")
        self.assertEqual(result["stdout"], "nodes 1 edges 1 cycle true\n")
        self.assertEqual(result["exit_code"], 0)

    def test_reader_failure_does_not_parse_a_partial_graph(self):
        prefix = BytesIO(b"a->b")

        def read(size):
            if prefix.tell():
                raise OSError("read failure")
            return prefix.read(size)

        result = self.from_reader(read)
        self.assertEqual(result["stdout"], "error: operation failed\n")
        self.assertEqual(result["exit_code"], 1)

    def test_exact_limit_still_checks_syntax(self):
        # The first byte is invalid so the parser need not scan a MiB.
        result = self.crank(b"!" + b" " * (1_048_576 - 1))
        self.assertEqual(result["stdout"], "error: invalid syntax at byte 0\n")
        self.assertEqual(result["exit_code"], 1)

    def test_input_limit_is_reported_without_graph_construction(self):
        data = BytesIO(b"!" + b" " * 1_048_576 + b"unread")
        result = self.from_reader(data.read)
        self.assertEqual(data.read(), b"unread")
        self.assertEqual(result["stdout"], "error: input exceeds 1048576 bytes\n")
        self.assertEqual(result["exit_code"], 1)
        self.assertFalse(result["diagnostics"])

if __name__ == "__main__": unittest.main()
