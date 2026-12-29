"""Bounds on record and enum parameters follow the closed nominal application."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.frontend.generic_data import GenericData
from crank_lang.frontend.modules import ParseCache, compile_path
from crank_lang.ir.ir import lower


class GenericDataBoundsTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source)
        if diagnostics: return diagnostics
        try: lower(checker)
        except Fault as fault: return [fault.diagnostic]
        return []

    def test_bad_unused_declarations(self):
        for decl, message in (
            ("type Box(comptime T: Type) where U: Allowed { value: T }", "U"),
            ("enum Slot(comptime T: Type) where T: Missing { Empty, Value(T) }", "Missing"),
            ("type Plain where T: Allowed { value: i32 }", "T"),
        ):
            with self.subTest(decl=decl):
                errors = self.checked(decl + "\nfn main() {}")
                self.assertEqual(errors[0].code, "E220")
                self.assertIn(message, errors[0].message)

    def test_two_parameters_supertraits_and_generic_impl(self):
        source = """
trait Allowed {}
trait Special: Allowed {}
impl Allowed for i32 {}
impl Special for i32 {}
type Item(comptime V: Type) { value: V }
impl(comptime T: Type) Allowed for Item(T) where T: Allowed {}
type Pair(comptime A: Type, comptime B: Type) where A: Allowed, B: Special {
    first: A, second: B
}
fn use(value: Pair(Item(i32), i32)) {}
fn main() {}
"""
        self.assertEqual(self.checked(source), [])
        for arg, text in (("Item(bool), i32", "Item(bool)"), ("Item(i32), bool", "bool")):
            with self.subTest(arg=arg):
                errors = self.checked(source.replace("Item(i32), i32", arg))
                self.assertEqual([e.code for e in errors], ["E223"], errors)
                self.assertIn(text, errors[0].message)

    def test_late_and_nested_applications(self):
        for suffix, line in (("late", 5), ("nested", 4)):
            path = Path(__file__).parent / "reject" / f"generic-data-bound-{suffix}.crk"
            _, checker, errors, _ = compile_path(path)
            if not errors:
                with self.assertRaises(Fault) as failed: lower(checker)
                errors = [failed.exception.diagnostic]
            self.assertEqual([e.code for e in errors], ["E223"])
            self.assertEqual(errors[0].token.line, line)
            self.assertIn("str does not implement Ordered", errors[0].message)

    def test_closed_applications_in_unused_templates(self):
        source = """
trait Allowed {}
impl Allowed for i32 {}
type Key(comptime T: Type) where T: Allowed { value: T }
type Wrapper(comptime T: Type) { key: Key(T) }
type Pair(comptime A: Type, comptime B: Type) { left: A, right: B }
enum Pending(comptime V: Type) { Empty, Value(Pair(V, Wrapper(i32))) }
fn main() {}
"""
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        self.assertEqual(checker.data.instances, {})
        self.assertFalse(any(name.startswith("@data_") for name in lower(checker).records))
        for application in ("Key(bool)", "Wrapper(bool)", "Pair(V, Key(bool))", "Pair(V, Wrapper(bool))"):
            with self.subTest(application=application):
                errors = self.checked(source.replace("Pair(V, Wrapper(i32))", application))
                self.assertEqual([e.code for e in errors], ["E223"])
                self.assertIn("bool does not implement Allowed", errors[0].message)

    def test_open_wrapper_can_close_a_nested_reference_constraint(self):
        source = """trait Allowed {}
impl Allowed for i32 {}
type Pick(comptime T: Type) where T: Allowed { item: ref T }
type Pair(comptime K: Type, comptime V: Type) { key: Pick(K), value: V }
type Forward(comptime A: Type, comptime B: Type) { pair: Pair(B, A) }
type Unused(comptime T: Type) { field: Forward(T, KEY) }
fn main() {}
"""
        for key in ("i32", "T", "bool"):
            with self.subTest(key=key):
                _, _, checker, issues = compile_source(source.replace("KEY", key))
                if key == "bool":
                    issue, = issues
                    self.assertEqual((issue.code, issue.token.line), ("E223", 6))
                    self.assertIn("bool does not implement Allowed", issue.message)
                else:
                    self.assertEqual(issues, [])
                    self.assertEqual(checker.data.instances, {})

    def test_changing_argument_cycles_fail_before_field_expansion(self):
        head = """trait Allowed {}
impl Allowed for bool {}
type Nest(comptime T: Type) { value: T }
type Wrap(comptime K: Type, comptime T: Type) where K: Allowed { key: ref K, child: """
        for tail in ("Wrap(bool, Nest(T)) }",
                     "Relay(T) }\ntype Relay(comptime T: Type) { wrap: Wrap(bool, Nest(T)) }"):
            with self.subTest(tail=tail), patch.object(
                    GenericData, "applied_fields", side_effect=AssertionError("expanded a cyclic declaration")):
                issue, = compile_source(head + tail + "\nfn main() {}")[3]
                self.assertEqual((issue.code, issue.token.line), ("E121", 4))
                self.assertIn("Wrap", issue.message)

    def test_editing_imported_bound_matches_fresh_check(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            library = entry.with_name("keys.crk")
            entry.write_text('import keys.{Key}\nfn main() { print(Key(i32) { value: 1 }) }\n')
            source = ('import "core:sort" as order\ntrait Missing {}\n'
                      'pub type Key(comptime T: Type) where T: order.Ordered { value: T }\n')
            cache = ParseCache()
            for bound, expected in (("order.Ordered", []), ("Missing", ["E223"]), ("order.Ordered", [])):
                library.write_text(source.replace("order.Ordered", bound))
                _, checker, errors, _ = compile_path(entry, parse_cache=cache)
                fresh = compile_path(entry)[2]
                self.assertEqual([e.code for e in errors], expected, errors)
                self.assertEqual([e.message for e in errors], [e.message for e in fresh])
                if not errors: lower(checker)
