"""Checking a sign uses the prefix type and the operand location without cloning syntax."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, Node, Token, Ty
from crank_lang.ir import ir


class LiteralRangeTests(unittest.TestCase):
    def negative(self, value, ty):
        sign = Token("op", "-", 0, 1, 1, 1, "ranges.crk")
        digits = Token("number", str(value), 1, 4, 1, 2, "ranges.crk")
        child = Node("literal", digits, value, attrs={"resolved": Ty("u64")})
        return Node("prefix", sign, "-", [child], {"resolved": Ty(ty)})

    def test_many_negations_read_each_range_once_without_copying(self):
        class Ranges(dict):
            reads = 0

            def get(self, name, default=None):
                self.reads += 1
                return super().get(name, default)

            def __contains__(self, name):
                self.reads += 1
                return super().__contains__(name)

            def __getitem__(self, name):
                self.reads += 1
                return super().__getitem__(name)

        bounds = Ranges(ir.INTEGER_RANGES)
        body = [self.negative(n, "i8") for n in range(1, 129)]
        fn = Node("fn", body[0].token, "f", children=body)
        before = fn.dump()
        with patch.object(ir.copy, "copy", wraps=ir.copy.copy) as copied, patch.object(ir, "INTEGER_RANGES", bounds):
            ir._validate_literals(fn)
        self.assertEqual(copied.call_count, 0)
        self.assertEqual(bounds.reads, len(body))
        self.assertEqual(fn.dump(), before)

    def test_plain_unary_and_binary_visit_left_first_without_reverse_iterators(self):
        left = self.negative(129, "i8")
        right = self.negative(130, "i8")
        unary = Node("prefix", left.token, "~", [left])
        root = Node("binary", left.token, "+", [unary, right])
        with patch.object(ir, "reversed", wraps=reversed, create=True) as reverse:
            with self.assertRaises(Fault) as caught:
                ir._validate_literals(root)
        reverse.assert_not_called()
        self.assertIs(caught.exception.diagnostic.token, left.children[0].token)

    def test_out_of_range_uses_prefix_type_and_operand_site(self):
        for value, ty, message in ((129, "i8", "Literal is outside i8 range"),
                                   (float("inf"), "f64", "Non-finite numeric literals are not supported")):
            node = self.negative(value, ty)
            with self.subTest(ty=ty), self.assertRaises(Fault) as caught:
                ir._validate_literals(node)
            diagnostic = caught.exception.diagnostic
            self.assertEqual((diagnostic.code, diagnostic.message), ("E103", message))
            self.assertIs(diagnostic.token, node.children[0].token)
