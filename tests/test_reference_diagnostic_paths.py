"""E172 and E223 locate the field that makes a nested record borrow storage."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.frontend.modules import compile_path


TYPES = """type Pick(comptime T: Type) { item: ref T }
type Row { selected: Pick(i32), later: Pick(i32) }
type Outer { nested: Row, direct: Pick(i32) }
"""


class ReferenceDiagnosticPaths(unittest.TestCase):
    def diagnose(self, source):
        return compile_source(TYPES + source + "\nfn main() {}\n")[3]

    def test_unused_generic_payload_names_the_field_and_has_a_repair(self):
        for payload, fields in (("ref T", []), ("Pick(T)", ["item"]), ("Row", ["selected", "item"])):
            with self.subTest(payload=payload):
                source = f"enum Result(comptime T: Type) {{ None, Some({payload}) }}"
                diagnostic, = self.diagnose(source)
                self.assertEqual((diagnostic.code, diagnostic.token.text), ("E172", "Some"))
                self.assertIn("store the value itself", diagnostic.hint)
                self.assertEqual([token.text for _, token in diagnostic.notes], fields)
                self.assertEqual(self.diagnose(source.replace(f"Some({payload})", "Some(T)")), [])

    def test_shortest_path_wins_and_ties_follow_source_order(self):
        for payload, first in (("Row", "selected"), ("Outer", "direct")):
            with self.subTest(payload=payload):
                diagnostic, = self.diagnose(f"enum Result {{ None, Some({payload}) }}")
                self.assertEqual(diagnostic.code, "E172")
                self.assertEqual([token.text for _, token in diagnostic.notes], [first, "item"])
                self.assertIn("Reference field item", diagnostic.notes[-1][0])
        self.assertEqual(self.diagnose("enum Result { None, Some(i32) }"), [])

    def test_comparisons_can_compare_the_borrowed_values(self):
        for record, expression, code, path in (
                ("Pick(i32)", "a == b", "E172", ["item"]),
                ("Row", "a == b", "E223", ["selected", "item"]),
                ("Outer", "assert_equal(a, b)", "E172", ["direct", "item"])):
            with self.subTest(record=record):
                body = expression if expression.startswith("assert_equal") else f"print({expression})"
                source = f"fn compare(a: {record}, b: {record}) {{ {body} }}"
                diagnostic, = self.diagnose(source)
                self.assertEqual(diagnostic.code, code)
                self.assertEqual([token.text for _, token in diagnostic.notes], path)
                access = ".".join(path)
                self.assertEqual(self.diagnose(source.replace(body, f"print(a.{access} == b.{access})")), [])

    def test_plain_equality_failure_has_no_borrow_notes(self):
        diagnostic, = self.diagnose("type Item { value: i32 }\nfn same(a: Item, b: Item) -> bool { return a == b }")
        self.assertEqual((diagnostic.code, diagnostic.notes), ("E223", ()))
        self.assertIn("from fields", diagnostic.hint)

    def test_generic_argument_and_enum_payload_share_the_same_path(self):
        argument, = self.diagnose("type Box(comptime T: Type) { value: T }\nfn visit(x: Box(Row)) {}")
        payload, = self.diagnose("enum Result { None, Some(Row) }")
        self.assertEqual((argument.code, argument.notes), ("E172", payload.notes))

    def test_cross_module_payload_notes_retain_the_declaring_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            library, entry = root / "library.crk", root / "main.crk"
            library.write_text("pub type Pick(comptime T: Type) { value: ref T }\n")
            source = """import library.{Pick}
type Row { chosen: Pick(i32) }
enum Result { None, Some(Row) }
fn main() {}
"""
            entry.write_text(source)
            diagnostic, = compile_path(entry)[2]
            self.assertEqual((diagnostic.code, diagnostic.token.text), ("E172", "Some"))
            self.assertEqual([(Path(t.file), t.text, t.line) for _, t in diagnostic.notes],
                             [(entry, "chosen", 2), (library, "value", 1)])
            entry.write_text(source.replace("Some(Row)", "Some(i32)"))
            self.assertEqual(compile_path(entry)[2], [])
