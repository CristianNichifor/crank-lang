"""Focused differential checks against the actual Crank interpreter entrypoint."""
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

    def crank(self, data):
        return crank.evaluate(SOURCE, compiled=self.compiled,
                            input_reader=lambda _limit: data, steps=20_000_000)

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

    def test_input_limit_is_reported_without_graph_construction(self):
        data = b" " * (1_048_576 + 1)
        result = self.crank(data)
        self.assertEqual(result["stdout"], "error: input exceeds 1048576 bytes\n")
        self.assertEqual(result["exit_code"], 1)
        self.assertFalse(result["diagnostics"])

if __name__ == "__main__": unittest.main()
