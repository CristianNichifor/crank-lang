"""Impl bounds must hold before first use, including after an imported enum edit."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.modules import ParseCache, compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower
from test_derived_hash import fold


PASS = Path(__file__).parent / "pass"
FIXTURE = PASS / "traits-derived-generic-enum.crk"
LIBRARY = PASS / "support" / "derived_generic_enum.crk"


class DerivedGenericEnumTests(unittest.TestCase):
    def test_hash_matches_tag_and_payload_words(self):
        _, checker, errors, _ = compile_path(FIXTURE)
        self.assertFalse(errors)
        checker.include_tests = False
        output = []
        Interpreter(lower(checker), output.append).run()
        self.assertEqual(output, [f"true {fold(1, 9 ^ 42)} {fold(2, 3 ^ 42, 2 ^ 42)}"])

    def test_unused_payloads_need_bounds_even_in_an_import(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text("import keys.{Entry}\nfn main() {}\n")
            source = LIBRARY.read_text()
            library = entry.with_name("keys.crk")
            cache = ParseCache()
            for trait in ("sort.Ordered", "Hash"):
                with self.subTest(trait=trait):
                    library.write_text(source)
                    self.assertFalse(compile_path(entry, parse_cache=cache)[2])
                    library.write_text(source.replace(f"where K: {trait} from fields", "from fields"))
                    errors = compile_path(entry, parse_cache=cache)[2]
                    fresh = compile_path(entry)[2]
                    self.assertEqual([(e.code, e.message) for e in errors], [(e.code, e.message) for e in fresh])
                    for label in ("Variant Entry.Value", "Field second of Entry.Pair"):
                        self.assertTrue(any(e.code == "E223" and label in e.message
                                            and trait.split(".")[-1] in e.message for e in errors), errors)
                    library.write_text(source)
                    self.assertFalse(compile_path(entry, parse_cache=cache)[2])

    def test_derived_methods_must_imply_permuted_equality_bounds(self):
        source = """import "core:sort"
trait Hash { fn hash(self: ref Self) -> u64 }
enum Either(comptime A: Type, comptime B: Type) { Left(A), Right(B) }
impl(comptime U: Type, comptime V: Type) Equal for Either(V, U) where V: Equal {
    fn equal(self: ref Self, other: ref Self) -> bool { return self == other }
}
impl(comptime K: Type, comptime L: Type) TRAIT for Either(K, L) where K: TRAIT, L: TRAIT + Equal from fields
fn main() {}
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            for trait in ("sort.Ordered", "Hash"):
                with self.subTest(trait=trait):
                    path.write_text(source.replace("TRAIT", trait))
                    errors = compile_path(path)[2]
                    self.assertEqual([e.code for e in errors], ["E229"], errors)
                    self.assertIn("Equal bound K: Equal", errors[0].message)
                    path.write_text(source.replace("K: TRAIT,", "K: TRAIT + Equal,").replace("TRAIT", trait))
                    self.assertFalse(compile_path(path)[2])
