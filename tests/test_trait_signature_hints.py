"""Trait constraint errors name the callee, the declaring trait and the required signature."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path

TRAIT = "trait Equal { fn equal(self: ref Self, other: ref Self) -> bool }\ntype Uid { raw: u32 }\n"
IMPL = "impl Equal for Uid { fn equal(self: ref Uid, other: ref Uid) -> bool { return self.raw == other.raw } }\n"
SAME = "fn same(comptime T: Type, a: ref T, b: ref T) -> bool where T: Equal { return Equal.equal(a, b) }\n"
WRAPPER = """type Wrapper(comptime T: Type) { value: T }
impl(comptime T: Type) Equal for Wrapper(T) where T: Equal {
    fn equal(self: ref Wrapper(T), other: ref Wrapper(T)) -> bool { return Equal.equal(self.value, other.value) }
}
"""


def diagnose(source):
    """The first diagnostic of a program with its hint and notes kept, or None when it compiles."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        try:
            diagnostics = compile_path(path)[2]
        except Fault as fault:
            return fault.diagnostic
        return diagnostics[0] if diagnostics else None


def note_texts(diagnostic):
    return [text for text, _ in diagnostic.notes]


class TraitConstraintContextTests(unittest.TestCase):
    def test_satisfied_constraints_compile_without_diagnostics(self):
        source = TRAIT + IMPL + SAME + WRAPPER + """fn main() {
    let a = Uid { raw: 1 }
    let w = Wrapper(Uid) { value: Uid { raw: 2 } }
    print(same(Uid, a, a))
    print(Equal.equal(a, a))
    print(same(Wrapper(Uid), w, w))
}
"""
        self.assertIsNone(diagnose(source))

    def test_signature_mismatch_spells_the_required_signature_and_first_difference(self):
        impl = "impl Equal for Uid { fn equal(self: ref Uid, other: Uid) -> bool { return self.raw == other.raw } }\n"
        found = diagnose(TRAIT + impl + "fn main() { print(1) }\n")
        self.assertIsNotNone(found)
        self.assertEqual(found.code, "E221")
        self.assertEqual(found.message, "equal does not match the signature in trait Equal")
        self.assertIn("Equal.equal is declared as fn equal(self: ref Self, other: ref Self) -> bool", found.hint)
        self.assertIn("In the impl for Uid, parameter 2 is other: Uid where the trait has other: ref Self", found.hint)
        self.assertEqual(note_texts(found), ["Trait Equal declares equal here"])
        self.assertIsNotNone(found.notes[0][1])

    def test_signature_mismatch_reports_a_differing_return_type(self):
        impl = "impl Equal for Uid { fn equal(self: ref Uid, other: ref Uid) -> i32 { return 1 } }\n"
        found = diagnose(TRAIT + impl + "fn main() { print(1) }\n")
        self.assertIsNotNone(found)
        self.assertEqual(found.code, "E221")
        self.assertIn("does not match the signature in trait Equal", found.message)
        self.assertIn("it returns i32 where the trait returns bool", found.hint)

    def test_signature_mismatch_reports_a_differing_parameter_count(self):
        impl = "impl Equal for Uid { fn equal(self: ref Uid) -> bool { return true } }\n"
        found = diagnose(TRAIT + impl + "fn main() { print(1) }\n")
        self.assertIsNotNone(found)
        self.assertEqual(found.code, "E221")
        self.assertIn("it takes 1 parameter where the trait takes 2", found.hint)

    def test_unmet_bound_names_the_callee_parameter_and_declaring_trait(self):
        source = TRAIT + IMPL + SAME + """type Raw { n: u8 }
fn main() {
    let r = Raw { n: 1 }
    print(same(Raw, r, r))
}
"""
        found = diagnose(source)
        self.assertIsNotNone(found)
        self.assertEqual(found.code, "E223")
        self.assertEqual(found.message, "Raw does not implement Equal")
        self.assertIn("same requires T: Equal", found.hint)
        self.assertIn("Trait Equal declared here", note_texts(found))
        self.assertNotIn("Candidate impl of Equal declared here", note_texts(found))

    def test_unmet_bound_names_the_candidate_impl_whose_own_bound_fails(self):
        source = TRAIT + IMPL + SAME + WRAPPER + """type Raw { n: u8 }
fn main() {
    let r = Wrapper(Raw) { value: Raw { n: 1 } }
    print(same(Wrapper(Raw), r, r))
}
"""
        found = diagnose(source)
        self.assertIsNotNone(found)
        self.assertEqual(found.code, "E223")
        self.assertIn("does not implement Equal", found.message)
        self.assertIn("same requires T: Equal", found.hint)
        self.assertIn("requires T: Equal, and Raw does not implement Equal", found.hint)
        self.assertIn("Candidate impl of Equal declared here", note_texts(found))

    def test_direct_call_on_a_type_without_an_impl_points_at_the_trait(self):
        source = TRAIT + IMPL + """type Raw { n: u8 }
fn main() {
    let r = Raw { n: 1 }
    print(Equal.equal(r, r))
}
"""
        found = diagnose(source)
        self.assertIsNotNone(found)
        self.assertEqual(found.code, "E223")
        self.assertEqual(found.message, "Raw does not implement Equal")
        self.assertIn("Equal.equal is called on Raw", found.hint)
        self.assertIn("Trait Equal declared here", note_texts(found))

    def test_method_outside_the_bounds_names_the_trait_that_declares_it(self):
        source = TRAIT + IMPL + """trait Rank { fn rank(self: ref Self) -> i32 }
impl Rank for Uid { fn rank(self: ref Uid) -> i32 { return 1 } }
fn twice(comptime T: Type, a: ref T) -> bool where T: Rank { return Equal.equal(a, a) }
fn main() {
    let a = Uid { raw: 1 }
    print(twice(Uid, a))
}
"""
        found = diagnose(source)
        self.assertIsNotNone(found)
        self.assertEqual(found.code, "E225")
        self.assertEqual(found.message, "equal is not provided by the bounds of T")
        self.assertIn("equal is declared by Equal", found.hint)
        self.assertIn("the bounds of T give Rank", found.hint)
        self.assertIn("Add T: Equal to the where clause", found.hint)


if __name__ == "__main__":
    unittest.main()
