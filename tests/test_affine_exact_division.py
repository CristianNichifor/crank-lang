"""An exact quotient by a positive literal is affine; any other quotient is refused."""
from itertools import product
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path: sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.frontend.frontend import Fault, Node, compile_source  # noqa: E402
from crank_lang.semantics.affine import Affine, expression  # noqa: E402

HELPERS = "fn stamp(left: mut []u8, right: mut []u8) { right[0] = left[0] }\n"
MAIN = "\nfn main() {}\n"
PARAMETERS = "data: mut []u8, other: mut []u8, k: usize, j: usize"


def compiled(body):
    """The program and the codes of what the checker found in fn f(PARAMETERS) { body }."""
    source = HELPERS + f"fn f({PARAMETERS}) {{ {body} }}" + MAIN
    try:
        program, _, _, diagnostics = compile_source(source)
    except Fault as error:
        return None, [found.code for found in error.diagnostics]
    return program, [found.code for found in diagnostics]


def end_bound(text):
    """The parsed end bound of data[0..text], from a program that holds only that one slice."""
    program, codes = compiled(f"stamp(mut data[0..{text}], mut other)")
    assert program is not None and "E112" not in codes, (text, codes)  # one slice is always legal
    pending = [program]
    while pending:
        node = pending.pop()
        if node.kind == "slice" and node.children[0].kind == "name" and node.children[0].value == "data":
            return node.children[2]
        pending.extend(child for child in node.children if isinstance(child, Node))
    raise AssertionError(f"no slice of data in {text}")


class ExactQuotientTests(unittest.TestCase):
    def refused(self, node):
        with self.assertRaises(Fault) as caught:
            expression(node, exact_division=True)
        self.assertEqual(caught.exception.diagnostic.code, "E180")

    def test_an_exact_quotient_normalizes_to_its_affine_form(self):
        for text, form in (
            ("(2 * k + 4) / 2", Affine(2, (("k", 1),))),
            ("(k + k) / 2", Affine(0, (("k", 1),))),
            ("(6 * k + 3 * j) / 3", Affine(0, (("j", 1), ("k", 2)))),
            ("(4 * k + 8) / (1 + 1) / 2", Affine(2, (("k", 1),))),
            ("(2 * k) / 1", Affine(0, (("k", 2),))),
            ("2 * ((2 * k) / 2) + 1", Affine(1, (("k", 2),))),
        ):
            with self.subTest(text=text):
                self.assertEqual(expression(end_bound(text), exact_division=True), form)

    def test_a_quotient_with_a_remainder_or_a_named_divisor_is_refused(self):
        for text in (
            "(2 * k + 1) / 2",          # the constant leaves a remainder
            "(3 * k) / 2",              # a coefficient leaves a remainder
            "k / 2",
            "(2 * k + 2 * j + 1) / 2",
            "(2 * k) / j",              # not a literal divisor
            "(2 * k) / (j - j + 2)",    # a name in the divisor, even canceled
            "(2 * k) / 2 * j",          # still nonlinear after the quotient
        ):
            with self.subTest(text=text):
                self.refused(end_bound(text))

    def test_a_quotient_keeps_the_symbols_of_what_it_read(self):
        form = expression(end_bound("(2 * k + 2 * j - 2 * j) / 2"), exact_division=True)
        self.assertEqual(form, Affine(0, (("k", 1),)))
        self.assertEqual(form.symbols, frozenset({"k", "j"}))

    def test_sizes_and_constraints_keep_their_grammar(self):
        node = end_bound("(2 * k + 4) / 2")
        for arguments in ((node,), (node, {"k"})):
            with self.assertRaises(Fault) as caught:
                expression(*arguments)
            self.assertEqual(caught.exception.diagnostic.code, "E180")

    def test_an_accepted_quotient_is_the_truncating_machine_quotient(self):
        token = end_bound("k").token
        literal = lambda value: Node("literal", token, value)
        for c0, c1, d in product(range(-6, 7), range(-6, 7), range(-3, 4)):
            scaled = Node("binary", token, "*", [literal(c1), Node("name", token, "x")])
            node = Node("binary", token, "/", [Node("binary", token, "+", [scaled, literal(c0)]), literal(d)])
            try:
                form = expression(node, exact_division=True)
            except Fault:
                # Every refusal is one of the stated reasons, so nothing exact but unsafe slips by.
                self.assertTrue(d <= 0 or c0 % d or c1 % d, (c0, c1, d))
                continue
            self.assertTrue(d > 0 and not c0 % d and not c1 % d, (c0, c1, d))
            coefficient = dict(form.terms).get("x", 0)
            for x in range(-5, 6):
                dividend = c0 + c1 * x
                truncated = abs(dividend) // d * (1 if dividend >= 0 else -1)
                self.assertEqual(form.constant + coefficient * x, truncated, (c0, c1, d, x))

    def test_overlap_and_unstable_quotients_stay_rejected(self):
        for end, start in (
            ("(2 * k + 1) / 2", "k"),       # disjoint at run time, but not by this proof
            ("(4 * k) / 2", "k"),           # 2 * k reaches past k
            ("(2 * k + 2) / 2", "k"),       # one byte overlaps
            ("(2 * k) / j", "k"),
            ("(2 * i) / 2", "i"),           # a mutable name
            ("(2 * k + i - i) / 2", "k"),   # even a canceled mutable read
        ):
            with self.subTest(end=end, start=start):
                _, codes = compiled(f"mut i: usize = 0 stamp(mut data[0..{end}], mut data[{start}..])")
                self.assertIn("E112", codes)


if __name__ == "__main__":
    unittest.main()
