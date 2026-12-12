"""Sign facts that let backends drop sqrt's domain check."""
from types import SimpleNamespace
import unittest

from crank_lang.ir.float_facts import never_negative, record_binding


F64 = SimpleNamespace(name="f64")


def node(kind, value=None, *children, **attrs):
    return SimpleNamespace(kind=kind, value=value, children=list(children), attrs={"resolved": F64, **attrs})


def name(binding):
    return node("name", "v", binding=binding)


def literal(value):
    return node("literal", value)


class NeverNegativeTest(unittest.TestCase):
    def test_square_of_one_place(self):
        self.assertTrue(never_negative(node("binary", "*", name(1), name(1)), set()))
        field = lambda: node("member", "x", name(1))
        self.assertTrue(never_negative(node("binary", "*", field(), field()), set()))

    def test_sum_of_squares(self):
        square = lambda b: node("binary", "*", name(b), name(b))
        total = node("binary", "+", node("binary", "+", square(1), square(2)), square(3))
        self.assertTrue(never_negative(total, set()))

    def test_unproven_operands(self):
        self.assertFalse(never_negative(node("binary", "*", name(1), name(2)), set()))
        self.assertFalse(never_negative(node("binary", "-", name(1), name(1)), set()))
        self.assertFalse(never_negative(literal(-1.0), set()))
        self.assertFalse(never_negative(node("prefix", "-", literal(0.0)), set()))
        other_field = node("binary", "*", node("member", "x", name(1)), node("member", "y", name(1)))
        self.assertFalse(never_negative(other_field, set()))

    def test_division_is_not_trusted(self):
        # 1.0 / -0.0 is -inf, and -0.0 itself counts as never negative.
        self.assertFalse(never_negative(node("binary", "/", literal(1.0), literal(-0.0)), set()))

    def test_immutable_binding_carries_the_fact(self):
        facts = set()
        record_binding(node("bind", "d", node("binary", "*", name(1), name(1)), binding=7, mutable=False), facts)
        self.assertEqual(facts, {7})
        self.assertTrue(never_negative(name(7), facts))

    def test_mutable_binding_carries_nothing(self):
        facts = set()
        record_binding(node("bind", "d", literal(1.0), binding=8, mutable=True), facts)
        self.assertEqual(facts, set())


if __name__ == "__main__":
    unittest.main()
