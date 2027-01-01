"""Repair advice for byte indexing and a repeated ordinary underscore binding."""
import unittest

from crank_lang.frontend.frontend import compile_source


class BindingHints(unittest.TestCase):
    def issue(self, source, code, token):
        errors = compile_source(source)[3]
        self.assertEqual([(e.code, e.token.text) for e in errors], [(code, token)])
        return errors[0]

    def accepts(self, source):
        self.assertEqual(compile_source(source)[3], [])

    def test_string_local_offers_two_checked_repairs(self):
        source = 'fn main() { let tag = "CQL1" let at = 1 print(tag[at]) }'
        diagnostic = self.issue(source, "E103", "[")
        self.assertEqual(diagnostic.message, "Indexing requires an array or slice")
        self.assertIn('let tag: []u8 = "CQL1"', diagnostic.hint)
        self.assertIn("view(tag)[at]", diagnostic.hint)
        self.accepts(source.replace("let tag", "let tag: []u8"))
        self.accepts(source.replace("tag[at]", "view(tag)[at]"))

    def test_direct_literal_keeps_escapes_and_avoids_existing_name(self):
        source = r'fn main() { let tag = 0 print("C\nL1"[tag]) }'
        hint = self.issue(source, "E103", "[").hint
        self.assertIn(r'let data: []u8 = "C\nL1"', hint)
        self.accepts(r'fn main() { let tag = 0 let data: []u8 = "C\nL1" print(data[tag]) }')

    def test_dynamic_strings_and_long_literals_only_need_a_view(self):
        for source in (
            'fn first(tag: str) -> u8 { return tag[0] }',
            'fn main() { mut tag = "one" tag = "two" print(tag[0]) }',
            'fn main() { let tag = "' + "a" * 100 + '" print(tag[0]) }',
        ):
            with self.subTest(source=source):
                hint = self.issue(source, "E103", "[").hint
                self.assertIn("view(tag)[0]", hint)
                self.assertNotIn("let tag", hint)
                self.accepts(source.replace("tag[0]", "view(tag)[0]"))
        self.assertFalse(self.issue("fn main() { let n = 1 print(n[0]) }", "E103", "[").hint)

    def test_duplicate_underscore_is_a_local(self):
        source = "fn main() { let _ = 1 let _ = 2 print(_) }"
        diagnostic = self.issue(source, "E104", "_")
        self.assertEqual(diagnostic.message, "Duplicate local binding _")
        self.assertIn("_ is a local name", diagnostic.hint)
        self.assertNotIn("try", diagnostic.hint)
        self.accepts(source.replace("let _ = 2", "let second = 2"))
        self.assertFalse(self.issue(source.replace("_", "x"), "E104", "x").hint)

    def test_duplicate_fallible_binding_suggests_handling_the_result(self):
        source = """error Bad { Empty }
fn check() -> Bad!void {}
fn main() -> Bad!void { let _ = check() let _ = check() }
"""
        self.assertIn("try or catch", self.issue(source, "E104", "_").hint)
        self.accepts(source.replace("let _ = check()", "try check()"))
