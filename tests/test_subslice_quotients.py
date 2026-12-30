"""Subslice bounds: an exact quotient by a positive literal splits a base like its affine form."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path: sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.frontend.frontend import Fault, compile_source  # noqa: E402

HELPERS = "fn stamp(left: mut []u8, right: mut []u8) { right[0] = left[0] }\n"
MAIN = "\nfn main() {}\n"
PARAMETERS = "data: mut []u8, other: mut []u8, k: usize, j: usize"


def codes(body, parameters=PARAMETERS):
    """The codes of what the checker found in fn f(parameters) with these body lines."""
    lines = "\n".join("    " + line for line in body)
    source = HELPERS + f"fn f({parameters}) {{\n{lines}\n}}" + MAIN
    try:
        diagnostics = compile_source(source)[3]
    except Fault as error:
        diagnostics = error.diagnostics
    return [found.code for found in diagnostics]


def split(left, right, base="data"):
    return f"stamp(mut {base}[{left}], mut {base}[{right}])"


class QuotientSubsliceTests(unittest.TestCase):
    def accepted(self, quotient, plain, **options):
        """The quotient form is checked exactly like the plain form it equals, with no overlap."""
        found = codes(quotient, **options)
        self.assertNotIn("E112", found, quotient)
        self.assertEqual(found, codes(plain, **options), quotient)

    def test_an_exact_quotient_splits_like_its_affine_form(self):
        for left, right, plain_left, plain_right in (
            ("0..(2 * k) / 2", "k..", "0..k", "k.."),
            ("0..(k + k) / 2", "k..", "0..k", "k.."),
            ("0..k", "(2 * k) / 2..", "0..k", "k.."),
            ("0..(2 * k + 4) / 2", "k + 2..", "0..k + 2", "k + 2.."),
            ("0..(4 * k + 8) / (1 + 1) / 2", "(3 * k + 6) / 3..", "0..k + 2", "k + 2.."),
            ("0..(6 * k + 3 * j) / 3", "j + 2 * k..", "0..2 * k + j", "j + 2 * k.."),
            ("0..k", "k..(2 * data.len) / 2", "0..k", "k..data.len"),
            ("0..(2 * k) / 2", "(2 * k + 2) / 2..", "0..k", "k + 1.."),  # a gap of one
        ):
            with self.subTest(left=left, right=right):
                self.accepted([split(left, right)], [split(plain_left, plain_right)])

    def test_an_immutable_copy_keeps_the_split_point(self):
        self.accepted(
            ["let half = k", split("0..(2 * half) / 2", "k..")],
            ["let half = k", split("0..half", "k..")],
        )

    def test_an_array_local_splits_at_an_exact_quotient(self):
        table = "mut table = [4]u8 { 1, 2, 3, 4 }"
        self.accepted(
            [table, split("0..(2 * k) / 2", "k..", "table")],
            [table, split("0..k", "k..", "table")],
            parameters="k: usize",
        )
        found = codes([table, split("0..(2 * k + 2) / 2", "k..", "table")], parameters="k: usize")
        self.assertIn("E112", found)

    def test_a_quotient_that_overlaps_is_rejected(self):
        for left, right in (
            ("0..(2 * k + 2) / 2", "k.."),       # k + 1 reaches one byte past k
            ("0..(4 * k) / 2", "k.."),           # 2 * k reaches past k
            ("0..k + 1", "(2 * k) / 2.."),
            ("0..(2 * k) / 2", "(2 * j) / 2.."),  # k and j are unordered
        ):
            with self.subTest(left=left, right=right):
                self.assertIn("E112", codes([split(left, right)]))

    def test_a_quotient_that_is_not_exact_keeps_the_whole_root_loan(self):
        for left, right in (
            ("0..(2 * k + 1) / 2", "k.."),       # disjoint at run time, but a remainder is rounded
            ("0..(3 * k) / 2", "2 * k.."),
            ("0..k / 2", "k.."),
            ("0..(2 * k) / j", "k.."),           # not a literal divisor
            ("0..(2 * k) / (j - j + 2)", "k.."),  # a name in the divisor, even canceled
            ("0..(2 * k) / 2 * j", "k * j.."),    # still nonlinear after the quotient
            ("0..k", "k..(2 * other.len) / 2"),  # the length of another base
        ):
            with self.subTest(left=left, right=right):
                self.assertIn("E112", codes([split(left, right)]))

    def test_a_mutable_name_in_a_quotient_is_not_stable(self):
        for left, right in (
            ("0..(2 * i) / 2", "i.."),
            ("0..(2 * k + i - i) / 2", "k.."),   # even a canceled mutable read
            ("0..(2 * k) / 2", "(2 * i) / 2.."),
        ):
            with self.subTest(left=left, right=right):
                self.assertIn("E112", codes(["mut i: usize = 0", split(left, right)]))


if __name__ == "__main__":
    unittest.main()
