"""Common checker operands avoid unrelated conversions without losing contextual typing."""
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Checker, Node, Ty, compile_source


class CheckerOperandTests(unittest.TestCase):
    def test_exact_operands_need_no_structural_or_string_comparison(self):
        checker = Checker(Node("program", None))
        ty = Ty("usize")
        node = Node("name", None, "index")
        equals = Ty.__eq__
        comparisons = []

        def counted(left, right):
            comparisons.append((left, right))
            return equals(left, right)

        with patch.object(Ty, "__eq__", counted):
            for _ in range(32):
                checker.expect_type(ty, ty, node)
        self.assertEqual(comparisons, [])
        # Sharing a descriptor never exempts a slice from its storage check.
        view = Ty("slice", ty)
        with patch.object(checker, "require_viewable", wraps=checker.require_viewable) as checked:
            checker.expect_type(view, view, node)
            checked.assert_called_once_with(view, node)

    def test_ordinary_integer_expressions_do_not_probe_for_time_operators(self):
        with patch.object(frontend, "time_arithmetic", wraps=frontend.time_arithmetic) as timed:
            self.assertEqual(compile_source("fn scale(n: u8) -> u8 { return (1 + 2) * n + n / (2 + 1) }")[3], [])
            self.assertEqual(timed.call_count, 0)
            source = "fn scale(d: time.Duration) -> time.Duration { return (1 + 2) * d / (2 + 1) }"
            self.assertEqual(compile_source(source)[3], [])
            self.assertEqual([call.args[0] for call in timed.call_args_list], ["*", "/"])

    def test_literal_conversions_and_errors(self):
        source = 'fn main() { let x: []u8 = "xyz" print("xyz" == x, x == "xyz") }'
        self.assertEqual(compile_source(source)[3], [])
        cases = [
            ("fn f(s: str) -> []u8 { return s }", "E103", "s", "Expected []u8, found str"),
            ("fn f(x: u8) -> u8 { return x + (255 + 1) }", "E382", "+", "Constant + overflows u8 and always traps"),
            ("fn f(x: u8) -> u8 { return (-2 + 1) + x }", "E103", "-", "Literal -2 is outside the range of u8"),
        ]
        for text, code, token, message in cases:
            with self.subTest(text=text):
                self.assertEqual([(d.code, d.token.text, d.message) for d in compile_source(text)[3]],
                                 [(code, token, message)])
