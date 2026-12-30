"""E360 for untyped arguments preserves the evidence from the rest of the call."""
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import compile_source


class UntypedArgumentHints(unittest.TestCase):
    def issue(self, source):
        found = compile_source(source)[3]
        self.assertEqual([d.code for d in found], ["E360"], [d.message for d in found])
        return found[0]

    def accepts(self, source):
        self.assertEqual([d.message for d in compile_source(source)[3]], [])

    def test_existing_reject_cases_and_both_repairs(self):
        for stem, call, explicit, alternative, hint, param in [
            ("generic-inference-literal-only", "keep(7)", "keep(i32, 7)", "keep(7 as i32)",
             "give the literal a type", "x"),
            ("open-constructor-argument", "is_none(Maybe.None)", "is_none(i32, Maybe.None)",
             "is_none(Maybe(i32).None)", "type arguments on the constructor", "value"),
            ("string-literal-bytes-undetermined", 'count("abc")', 'count(u8, "abc")',
             'count(view("abc"))', "view(...) to infer T as u8", "data"),
        ]:
            with self.subTest(stem=stem):
                source = (Path(__file__).parent / "reject" / (stem + ".crk")).read_text(encoding="utf-8")
                issue = self.issue(source)
                self.assertIn(hint, issue.hint)
                self.assertIn("Pass T first", issue.hint)
                self.assertEqual(issue.notes[0][1].text, param)
                self.accepts(source.replace(call, explicit))
                self.accepts(source.replace(call, alternative))

    def test_later_argument_was_checked_first(self):
        prefix = ("fn pair(comptime A: Type, comptime B: Type, a: A, b: B) {}\n"
                  "fn f(){ let right:i64=3 ")
        issue = self.issue(prefix + "pair(-7,right) }")
        self.assertIn("parameter A", issue.message)
        self.assertIn("all comptime arguments in order (A, B)", issue.hint)
        self.assertEqual([(note, token.text) for note, token in issue.notes],
                         [("Parameter a is declared here as A", "a"), ("From b, B = i64", "right")])
        self.accepts(prefix + "let left:i32=-7 pair(left,right) }")
        self.accepts(prefix + "pair(i32,i64,-7,right) }")

    def test_result_context_and_array_length_supply_other_slots(self):
        source = ("fn pair(comptime A: Type, comptime B: Type, a: A, b: B) -> B {return b}\n"
                  "fn f(){ let x:i64=pair(7,4) }")
        self.assertEqual(self.issue(source).notes[1][0], "From expected result, B = i64")
        self.accepts(source.replace("pair(7,4)", "pair(u8,i64,7,4)"))
        source = ("fn pair(comptime N: usize, comptime B: Type, xs: [N]u8, b: B) {}\n"
                  "fn f(){ pair([2]u8 {1,2}, 4) }")
        self.assertEqual(self.issue(source).notes[1][0], "From xs, N = 2")
        self.accepts(source.replace("pair([", "pair(2,u8,["))
