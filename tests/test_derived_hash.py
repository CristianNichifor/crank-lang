"""Field-derived hashes use the active variant and ordinary field dispatch."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ParseCache, compile_path


ROOT = Path(__file__).resolve().parent


def fold(*words):
    state = 14695981039346656037
    for word in words:
        state = ((state ^ word) * 1099511628211) % (1 << 64)
    return state


class DerivedHashTests(unittest.TestCase):
    def test_derivation_sites(self):
        for case, code, message, line in (
            ("field", "E223", "Field label of Event.Point has type str", 3),
            ("unused", "E223", "Field value of Key has type K", 3),
            ("bound", "E229", "does not satisfy the Equal bound K: Equal", 7),
            ("equal", "E229", "Deriving Hash for State requires an impl of Equal", 4),
        ):
            with self.subTest(case=case):
                path = ROOT / "reject" / f"traits-derived-hash-{case}.crk"
                try:
                    _, _, errors, _ = compile_path(path)
                except Fault as fault:
                    errors = [fault.diagnostic]
                self.assertEqual(len(errors), 1, errors)
                self.assertEqual(errors[0].code, code)
                self.assertIn(message, errors[0].message)
                self.assertEqual(errors[0].token.line, line)

    def test_generic_hash_supertrait_requires_implied_equality_bounds(self):
        # No call in the importer should be needed to detect a bad derivation.
        source = """pub trait Strict {}
pub trait Hash: Equal { fn hash(self: ref Self) -> u64 }
pub type Key(comptime T: Type) where T: Hash { value: T }
impl(comptime U: Type) Equal for Key(U) where U: Equal {
    fn equal(self: ref Self, other: ref Self) -> bool { return self == other }
}
impl(comptime K: Type) Hash for Key(K) where K: Hash from fields
"""
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text("import keys.{Key}\nfn main() {}\n")
            library = entry.with_name("keys.crk")
            cache = ParseCache()
            for bound in ("Equal", "Strict", "Equal"):
                library.write_text(source.replace("where U: Equal", "where U: " + bound))
                errors = compile_path(entry, parse_cache=cache)[2]
                fresh = compile_path(entry)[2]
                self.assertEqual([(e.code, e.message) for e in errors], [(e.code, e.message) for e in fresh])
                self.assertEqual([e.code for e in errors], ["E229"] if bound == "Strict" else [])
                if errors:
                    self.assertIn("the Equal bound K: Strict", errors[0].message)
                    self.assertEqual(errors[0].token.line, 7)

    def test_imported_trait_and_signature(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            library = path.with_name("keys.crk")
            signature = "pub trait Hash { fn hash(self: ref Self) -> u64 }"
            library.write_text(signature)
            path.write_text("""import keys.{Hash}
enum State { Pending, Ready }
impl Equal for State from fields
impl Hash for State from fields
fn main() { let s = State.Ready print(Hash.hash(s)) }
""")
            self.assertFalse(compile_path(path)[2])
            library.write_text(signature.replace("u64", "u32"))
            try:
                _, _, errors, _ = compile_path(path)
            except Fault as fault:
                errors = [fault.diagnostic]
            self.assertEqual(errors[0].code, "E221")

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_four_backends_match_word_fold(self):
        from tools.checks import fuzz_differential as fuzz

        source = (ROOT / "pass" / "traits-derived-hash.crk").read_text()
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        pair = fold(3 ^ 42, 5 ^ 42)
        self.assertEqual(list(map(int, results["interpreter"]["output"].split())), [pair, fold(1, pair), fold(0)])
