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

    def test_scalar_equality_keeps_literal_types_and_diagnostics_without_aggregate_queries(self):
        def checked(source):
            program, _, _, diagnostics = compile_source(source)
            return program.dump(), [(d.code, d.message, d.hint, d.token.start) for d in diagnostics]

        for expression, code in (("x == 255 and 'a' != x", None), ("true != false", None),
                                 ("256 == x", "E103"), ("x != -1", "E103"), ("x == true", "E103")):
            with self.subTest(expression=expression):
                source = f"fn same(x: u8) -> bool {{ return {expression} }}"
                with patch.object(Checker, "_scalar_equality", return_value=False):
                    reference = checked(source)
                with (patch.object(Checker, "user_equality", side_effect=AssertionError("trait lookup")),
                      patch.object(Checker, "match_text", side_effect=AssertionError("text conversion"))):
                    answer = checked(source)
                self.assertEqual(answer, reference)
                self.assertEqual([d[0] for d in answer[1]], [code] if code else [])

    def test_nominal_and_structured_operands_still_use_full_comparison(self):
        checker = Checker(Node("program", None))
        integer = Ty("i32")
        self.assertTrue(checker._scalar_equality(integer, integer))
        for ty in (frontend.TIME_DURATION, Ty("u32", integer, "id"), Ty("i32", args=(integer,)),
                   Ty("ref", integer), Ty("slice", integer), Ty("Record")):
            self.assertFalse(checker._scalar_equality(integer, ty))
            self.assertFalse(checker._scalar_equality(ty, integer))
        checker.records["i32"] = Node("type", None, "i32")
        self.assertFalse(checker._scalar_equality(integer, integer))

    def test_one_storage_classification_per_slice_index_preserves_both_owner_marks(self):
        original, calls = Checker.owning_element, []

        def observed(checker, ty):
            calls.append(ty)
            return original(checker, ty)

        for element, read, owner in (("u8", "xs[0]", False), ("Buffer(u8)", "xs[0].len", True)):
            with self.subTest(element=element), patch.object(Checker, "owning_element", observed):
                calls.clear()
                source = f"fn first(xs: []{element}) -> {'usize' if owner else 'u8'} {{ return {read} }}"
                program, _, _, diagnostics = compile_source(source)
                self.assertEqual(diagnostics, [])
                self.assertEqual(len(calls), 1)
                result = program.children[0].children[0].children[0]
                index = result.children[0] if owner else result
                self.assertEqual(index.kind, "index")
                for mark in ("owning_element_projection", "readonly_slice_projection"):
                    self.assertEqual(mark in index.attrs, owner)

    def test_literal_walk_needs_no_recursion_and_checks_named_constant_type(self):
        one = Node("literal", None, 1)
        integer = Ty("i32")
        constant = Node("literal", None, 3, attrs={"constant_type": integer})
        tree = Node("prefix", None, "~", [constant])
        for _ in range(128):
            tree = Node("binary", None, "+", [tree, one])
        with patch.object(frontend, "literal_arithmetic", wraps=frontend.literal_arithmetic) as walk:
            self.assertTrue(walk(tree, integer))
            self.assertEqual(walk.call_count, 1)
        self.assertFalse(frontend.literal_arithmetic(tree))
        self.assertFalse(frontend.literal_arithmetic(tree, Ty("u8")))
        self.assertFalse(frontend.literal_arithmetic(Node("binary", None, "+", [one, Node("name", None, "x")])))
