"""E110 names the edit that fits the binding: a let, a parameter or a loop variable."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import compile_source

VIEW = "It is a read-only view; change the storage it borrows, or a copy of it."


def e110(source):
    found = [d for d in compile_source(source)[-1] if d.code == "E110"]
    assert found, [(d.code, d.message) for d in compile_source(source)[-1]]
    return found[0]


class ImmutableBindingHints(unittest.TestCase):
    def test_value_parameter_names_mut_mode_and_a_copy(self):
        found = e110("fn update(n: i32) { n += 1 }\nfn main() {}\n")
        self.assertIn("Cannot mutate immutable binding 'n'", found.message)
        self.assertIn("parameter passed by value", found.hint)
        self.assertIn("'n: mut i32'", found.hint)
        self.assertIn("pass 'mut' at each call", found.hint)
        self.assertIn("mut local = n", found.hint)
        self.assertNotIn("instead of let", found.hint)

    def test_ref_parameter_offers_no_copy(self):
        found = e110("fn write(p: ref i32) { p = 2 }\nfn main() {}\n")
        self.assertIn("Cannot mutate immutable binding 'p'", found.message)
        self.assertIn("parameter passed ref", found.hint)
        self.assertIn("'p: mut i32'", found.hint)
        self.assertNotIn("mut local", found.hint)
        self.assertNotIn("instead of let", found.hint)

    def test_slice_parameter_keeps_the_view_text_and_adds_the_signature(self):
        found = e110("fn zero(items: []u8) { items[0] = 0 }\nfn main() {}\n")
        self.assertIn("Cannot mutate immutable binding 'items'", found.message)
        self.assertTrue(found.hint.startswith(VIEW), found.hint)
        self.assertIn("'items: mut []u8'", found.hint)
        self.assertIn("pass 'mut' at each call", found.hint)

    def test_loop_variable_names_for_mut(self):
        found = e110("fn main() { mut xs = [2]i32 { 1, 2 } for x in xs { x = 0 } }\n")
        self.assertIn("Cannot mutate immutable binding 'x'", found.message)
        self.assertIn("for mut x in", found.hint)
        self.assertNotIn("instead of let", found.hint)

    def test_loop_element_shadowing_the_collection_needs_a_new_name(self):
        source = "fn main() { mut xs = [2]i32 { 1, 2 } for xs in xs { xs = 0 } }"
        hint = e110(source).hint
        self.assertIn("different name", hint)
        self.assertNotIn("for mut xs in", hint)
        self.assertEqual(compile_source(source.replace("for xs in xs { xs", "for mut x in xs { x"))[3], [])

    def test_copy_name_avoids_existing_binding(self):
        hint = e110("fn update(n: i32) { let local = n n += 1 } fn main() {}").hint
        self.assertIn("mut local_copy = n", hint)

    def test_local_hints_are_unchanged(self):
        # The editor's "Make local binding mutable" action matches this hint exactly.
        self.assertEqual(e110("fn main() { let x = 1 x = 2 }\n").hint, "Declare 'x' with mut instead of let.")
        self.assertEqual(e110("fn bump(n: mut i32) { n += 1 }\nfn main() { let count = 1 bump(mut count) }\n").hint,
                         "Declare 'count' with mut instead of let.")
        self.assertEqual(e110("fn main() { let xs = [1]u8 { 1 } let bytes = view(xs) bytes[0] = 2 }\n").hint, VIEW)


if __name__ == "__main__":
    unittest.main()
