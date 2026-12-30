"""A text that two literals of one match spell: which arm holds the first, and what to remove."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path: sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.frontend.frontend import compile_source  # noqa: E402

MAIN = "\nfn main() {}\n"


def found_in(arms, parameter="t: str"):
    return compile_source(f"fn f({parameter}) {{\n    match t {{\n{arms}        _ {{}}\n    }}\n}}" + MAIN)[3]


class RepeatedTextTests(unittest.TestCase):
    def test_a_repeat_in_one_arm_says_so(self):
        found = found_in('        "a", "b", "a" {}\n')[0]
        self.assertEqual((found.code, found.token.line, found.token.col), ("E701", 3, 19))
        self.assertEqual(found.message, 'The text "a" is listed twice in one arm')
        self.assertEqual(found.hint, 'It is the text "a" on line 3, column 9; remove the repeat.')
        (note, first), = found.notes
        self.assertIn("listed here first", note)
        self.assertEqual((first.line, first.col), (3, 9))

    def test_a_later_arm_is_told_that_it_never_runs(self):
        found = found_in('        "a" {}\n        "b", "a" {}\n')[0]
        self.assertEqual((found.code, found.token.line, found.token.col), ("E701", 4, 14))
        self.assertEqual(found.message, 'The text "a" already has an arm')
        self.assertIn('"a" on line 3; remove one of them.', found.hint)
        self.assertIn("never runs for it", found.hint)
        self.assertNotIn("same bytes", found.hint)
        (note, first), = found.notes
        self.assertEqual((first.line, first.col), (3, 9))

    def test_two_spellings_of_one_text_are_named(self):
        for arms, message in (('        "a" {}\n        "\\x61" {}\n', 'The text "\\x61" already has an arm'),
                              ('        "\\x61", "a" {}\n', 'The text "a" is listed twice in one arm')):
            with self.subTest(arms=arms):
                found = found_in(arms, "t: []u8")[0]
                self.assertEqual((found.code, found.message), ("E701", message))
                self.assertIn("The two spellings are the same bytes.", found.hint)

    def test_different_texts_stay_accepted(self):
        for parameter in ("t: str", "t: []u8"):
            with self.subTest(parameter=parameter):
                found = found_in('        "a", "A", "" {}\n        " ", "aa" {}\n        "b" {}\n', parameter)
                self.assertEqual([each.code for each in found], [])


if __name__ == "__main__":
    unittest.main()
