"""Private object-safety analysis over the existing static trait dispatchers."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.frontend.modules import compile_path
from crank_lang.frontend.traits import _borrowed_view_methods, _object_safety_violations


class ObjectSafetyTests(unittest.TestCase):
    def checker(self, source, library=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(source + "\nfn main() {}\n")
            if library is not None:
                path.with_name("lib.crk").write_text(library)
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            return checker

    def test_borrowed_receivers_fixed_types_defaults_and_markers(self):
        checker = self.checker("""error ReadError { Empty }
trait Marker {}
trait Reader: Marker {
    fn read(self: ref Self, offset: usize) -> ReadError!u8
    fn reset(self: mut Self)
    fn ready(self: ref Self) -> bool { return true }
}
""")
        self.assertEqual(_object_safety_violations(checker, "Reader"), [])
        self.assertEqual(_object_safety_violations(checker, "Marker"), [])

    def test_view_filters_mutation_and_preserves_qualified_inherited_methods(self):
        checker = self.checker("""trait Marker {}
trait Root { fn read(self: ref Self) -> u8 }
trait Left: Root { fn clear(self: mut Self) }
trait Right: Root { fn clear(self: mut Self) }
trait Child: Left + Right { fn ready(self: ref Self) -> bool { return true } }
trait Invalid: Child { fn copy(self: ref Self) -> Self }
""")
        readonly = [("Root", "read"), ("Child", "ready")]
        writable = readonly + [("Left", "clear"), ("Right", "clear")]
        self.assertCountEqual(_borrowed_view_methods(checker, "Child", mutable=False), readonly)
        self.assertCountEqual(_borrowed_view_methods(checker, "Child", mutable=True), writable)
        for mutable in (False, True):
            self.assertEqual(_borrowed_view_methods(checker, "Marker", mutable=mutable), ())
            self.assertIsNone(_borrowed_view_methods(checker, "Invalid", mutable=mutable))

    def test_ineligible_source_signatures(self):
        checker = self.checker("""type Box(comptime T: Type) { value: T }
trait Associated { fn make() -> Self }
trait Value { fn consume(self: Self) }
trait Generic { fn read(self: ref Self, comptime T: Type) -> T }
trait OtherSelf { fn same(self: ref Self, other: ref Self) -> bool }
trait ReturnSelf { fn copy(self: ref Self) -> Self }
trait NestedSelf { fn values(self: ref Self) -> []Self }
trait NestedArgument { fn box(self: ref Self) -> Box(Self) }
trait Callback { fn call(self: ref Self, f: fn(Self) -> u8) }
trait AssociatedType { type Item fn get(self: ref Self) -> Item }
""")
        cases = {
            "Associated": ("make", "associated function"),
            "Value": ("consume", "receiver must be ref Self or mut Self"),
            "Generic": ("read", "comptime parameter"),
            "OtherSelf": ("same", "signature depends on Self or an associated type outside the receiver"),
            "ReturnSelf": ("copy", "signature depends on Self or an associated type outside the receiver"),
            "NestedSelf": ("values", "signature depends on Self or an associated type outside the receiver"),
            "NestedArgument": ("box", "signature depends on Self or an associated type outside the receiver"),
            "Callback": ("call", "signature depends on Self or an associated type outside the receiver"),
            "AssociatedType": ("get", "signature depends on Self or an associated type outside the receiver"),
        }
        for trait, (method, reason) in cases.items():
            with self.subTest(trait=trait):
                self.assertEqual(_object_safety_violations(checker, trait), [(trait, method, reason)])

    def test_inherited_methods_use_resolved_identity_and_deduplicate_diamonds(self):
        checker = self.checker('''import "project:lib"
trait Parent { fn read(self: ref Self) -> u8 }
trait Left: lib.Parent {}
trait Right: lib.Parent {}
trait Child: Left + Right {}
''', "pub trait Parent { fn make() -> Self }\n")
        parent, = checker.trait_supers["Left"]
        self.assertNotEqual(parent, "Parent")
        self.assertEqual(_object_safety_violations(checker, "Parent"), [])
        self.assertEqual(_object_safety_violations(checker, "Child"), [(parent, "make", "associated function")])


if __name__ == "__main__":
    unittest.main()
