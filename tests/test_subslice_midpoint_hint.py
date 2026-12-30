"""E112 for two adjacent mutable slices that meet at one inline midpoint names the let that fixes it."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path: sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.frontend.frontend import Fault, compile_source  # noqa: E402

HELPERS = (
    "fn stamp(left: mut []u8, right: mut []u8) { right[0] = left[0] }\n"
    "fn half(n: usize) -> usize { return n / 2 }\n"
)
MAIN = "\nfn main() {}\n"
PARAMETERS = "data: mut []u8, k: usize, j: usize"
MESSAGE = "Overlapping access to 'data' in call to stamp"
GENERIC = "Make an explicit value copy before the call."


def found(body):
    """What the checker reports for fn f(PARAMETERS) with these body lines."""
    lines = "\n".join("    " + line for line in body)
    source = HELPERS + f"fn f({PARAMETERS}) {{\n{lines}\n}}" + MAIN
    try:
        return list(compile_source(source)[3])
    except Fault as error:
        return list(error.diagnostics)


def split(left, right):
    return f"stamp(mut data[{left}], mut data[{right}])"


class MidpointHintTests(unittest.TestCase):
    def overlap(self, body):
        """The one E112 of this body: the refusal itself must stay."""
        refused = [d for d in found(body) if d.code == "E112"]
        self.assertEqual(len(refused), 1, body)
        self.assertEqual(refused[0].message, MESSAGE)
        return refused[0]

    def test_an_inline_midpoint_is_refused_with_the_let_that_fixes_it(self):
        for middle, shown in (
            ("k / 2", "k / 2"),
            ("data.len / 2", "data.len / 2"),
            ("(k + j) / 2", "(k + j) / 2"),
            ("k / 2 + 1", "(k / 2) + 1"),
        ):
            with self.subTest(middle=middle):
                hint = self.overlap([split(f"0..{middle}", f"{middle}..")]).hint
                self.assertIn(f"let mid = {shown}", hint)
                self.assertIn("slice of data", hint)
                self.assertNotIn(GENERIC, hint)

    def test_a_closed_right_slice_gets_the_same_advice(self):
        hint = self.overlap([split("j..k / 2", "k / 2..k")]).hint
        self.assertIn("let mid = k / 2", hint)

    def test_the_bound_local_is_accepted(self):
        plain = [d.code for d in found(["let mid = k", split("0..mid", "mid..")])]
        self.assertNotIn("E112", plain)
        for middle in ("k / 2", "data.len / 2", "(k + j) / 2"):
            with self.subTest(middle=middle):
                bound = [d.code for d in found([f"let mid = {middle}", split("0..mid", "mid..")])]
                self.assertNotIn("E112", bound)
                self.assertEqual(bound, plain)

    def test_a_taken_name_is_not_suggested(self):
        hint = self.overlap(["let mid = j", split("0..k / 2", "k / 2..")]).hint
        self.assertNotIn("let mid =", hint)
        self.assertIn("let middle = k / 2", hint)

    def test_module_symbols_and_namespaces_are_not_suggested(self):
        source = ('import "base:mem" as mid\nfn middle() {}\n' + HELPERS
                  + f"fn f({PARAMETERS}) {{ " + split("0..k / 2", "k / 2..") + " }" + MAIN)
        diagnostics = compile_source(source)[3]
        self.assertEqual([d.code for d in diagnostics], ["E112"])
        self.assertIn("let split_at = k / 2", diagnostics[0].hint)
        fixed = source.replace("k / 2", "split_at").replace("stamp(mut", "let split_at = k / 2 stamp(mut")
        self.assertEqual(compile_source(fixed)[3], [])

    def test_no_let_is_suggested_where_binding_would_not_help(self):
        for body in (
            [split("0..k / 2", "k..")],                               # not one shared bound
            [split("0..k / 2", "j / 2..")],
            [split("0..k / 2 + 1", "k / 2..")],                       # a real overlap
            [split("0..half(k)", "half(k)..")],                       # a call is not rebound for the user
            ["mut i: usize = 0", split("0..i / 2", "i / 2..")],       # a mutable read
            ["mut i: usize = 0", split("i..k / 2", "k / 2..")],       # the outer bound is still unproven
            [split("0..k + 1", "k..")],                               # affine bounds that overlap
        ):
            with self.subTest(body=body):
                hint = self.overlap(body).hint
                self.assertNotIn("let ", hint)
                self.assertEqual(hint, GENERIC)


if __name__ == "__main__":
    unittest.main()
