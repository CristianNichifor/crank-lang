"""Token-level checks for safe shorthand proposals, before backend verification."""
import unittest

from crank_lang.tooling.fix_rules import SpanParser, byte_strings, field_shorthand
from crank_lang.tooling.source_fixes import apply


class GroupedValues(unittest.TestCase):
    def proposals(self, rule, text):
        parser = SpanParser(text)
        parser.finish()
        places = list(rule(parser))
        return apply(text, [place for place in places if not place.refused])[0], [
            place.refused for place in places if place.refused]

    def test_only_the_matching_name_loses_its_explicit_value(self):
        source = 'fn main() { let r = Row { a: ((a)), b: (x), c: (c + 1), d: (d).field, e: (e) } }'
        expected = source.replace("a: ((a))", "a").replace("e: (e)", "e")
        self.assertEqual(self.proposals(field_shorthand, source), (expected, []))

    def test_comments_after_the_value_and_before_the_comma_survive(self):
        record = 'fn main() { let r = Row { a: (a // why\n), } }'
        call = 'fn main() { let v: []u8 = view(("a"), // why\n) }'
        for rule, text in [(field_shorthand, record), (byte_strings, call)]:
            self.assertEqual(self.proposals(rule, text), (text, ["a comment would be lost"]))

    def test_only_bare_string_views_are_candidates(self):
        source = 'fn main() { print(view((("a")),), view("b",), view(("c"),).len, view("d",)[0], view(s)) }'
        expected = source.replace('view((("a")),)', '"a"').replace('view("b",)', '"b"')
        self.assertEqual(self.proposals(byte_strings, source), (expected, []))
        self.assertEqual(self.proposals(byte_strings, expected), (expected, []))
