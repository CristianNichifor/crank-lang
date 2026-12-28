"""Structural fields and bounded equality derivation for generic data."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ParseCache, compile_path


ROOT = Path(__file__).resolve().parents[1]


class DerivedGenericFieldsTests(unittest.TestCase):
    def test_missing_bounds_and_local_impls_point_to_fields(self):
        for name, code, message, line in (
            ("generic-head", "E223", "Field value of Box has type T", 2),
            ("generic-equal-use", "E223", "Missing does not implement Equal", 7),
            ("generic-equal-variant", "E223", "Variant Reply.Value has type R", 2),
            ("generic-equal-named", "E223", "Field key of Reply.Data has type R", 2),
            ("generic-equal-nested", "E223", "Field nested of Outer has type Inner", 4),
            ("generic-equal-concrete", "E237", "Field bad of Row has type Missing", 3),
            ("mixed-fields", "E237", "Field payload of Event.Data has type Missing", 4),
        ):
            with self.subTest(case=name):
                path = ROOT / "tests" / "reject" / f"traits-derived-{name}.crk"
                try:
                    _, _, errors, _ = compile_path(path)
                except Fault as caught:
                    errors = [caught.diagnostic]
                self.assertEqual(len(errors), 1, errors)
                self.assertEqual(errors[0].code, code)
                self.assertIn(message, errors[0].message)
                self.assertEqual(errors[0].token.line, line)

    def test_generic_reference_fields_reject_derived_methods_before_use(self):
        box = "type Box(comptime T: Type) { item: ref T }\n"
        nested = """impl(comptime T: Type) Equal for Box(T) where T: Equal {
    fn equal(self: ref Self, other: ref Self) -> bool { return self.item == other.item }
}
type Outer(comptime T: Type) { nested: Box(T) }
"""
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            for trait, start in (("Equal", ""), ("Hash", "trait Hash { fn hash(self: ref Self) -> u64 }\n"),
                                 ("sort.Ordered", 'import "core:sort"\n'),
                                 ("format.Describe", 'import "core:format"\n')):
                for name, body, field in (("Box", box, "item"), ("Outer", box + nested, "nested")):
                    with self.subTest(trait=trait, record=name):
                        impl = f"impl(comptime T: Type) {trait} for {name}(T) where T: {trait} from fields"
                        entry.write_text(start + body + impl + "\nfn main() {}\n")
                        errors = compile_path(entry)[2]
                        self.assertEqual([e.code for e in errors], ["E237"])
                        self.assertIn(f"Field {field} of {name}", errors[0].message)
                        self.assertIn("reference", errors[0].message)

    def test_imported_equality_rechecks_bounds_after_edit(self):
        library = """module cells
pub enum Cell(comptime T: Type) { Empty, Value(T) }
impl(comptime U: Type) Equal for Cell(U) where U: Equal from fields
"""
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text("""import cells.{Cell}
type Key { raw: i32 }
impl Equal for Key from fields
fn main() {
    let a = Cell(Key).Value(Key { raw: 3 })
    print(Equal.equal(a, a))
}
""")
            cache = ParseCache()
            for source in (library, library.replace(" where U: Equal", ""), library):
                (entry.parent / "cells.crk").write_text(source)
                errors = compile_path(entry, parse_cache=cache)[2]
                fresh = compile_path(entry)[2]
                self.assertEqual([(e.code, e.message) for e in errors], [(e.code, e.message) for e in fresh])
                self.assertEqual([e.code for e in errors], [] if source == library else ["E223"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_derived_and_builtin_equality_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz

        for path, expected in (
            ("tests/pass/traits-derived-generic-fields.crk", [b"true", b"false", b"false"] * 2),
            ("benchmarks/traits/derived-generic-fields.crk", [b"100"]),
            ("tests/pass/traits-derived-generic-equal.crk", [b"true", b"false", b"true", b"true"]),
        ):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as folder:
                results = fuzz.execute((ROOT / path).read_text(), folder)
                self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                self.assertFalse(fuzz.divergence(results), results)
                self.assertEqual(results["interpreter"]["status"], "exit:0")
                self.assertEqual(results["interpreter"]["output"].split(), expected)
