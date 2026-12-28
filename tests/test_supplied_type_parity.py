"""Cleanup implementations in a caller must not change imported generic IR."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore


class SuppliedTypeParity(TestCase):
    def test_unrelated_cleanup_in_entry_preserves_specialization(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "helper.crk").write_text("""
fn identity(comptime T: Type, value: T) -> T { return value }
pub fn answer() -> i32 { return identity(i32, 42) }
""", encoding="utf-8")
            entry = root / "main.crk"
            main = """import helper.{answer}
fn main() -> i32 { return answer() }
"""
            cleanup = """import "base:cleanup"
type Owner { id: i32 }
impl cleanup.Cleanup for Owner { fn cleanup(self: mut Self) { print(self.id) } }
"""
            entry.write_text(main, encoding="utf-8")
            store = program_join.keep(ModuleStore(entry))
            for source in (main, cleanup + main, main):
                entry.write_text(source, encoding="utf-8")
                program_join.check_program(store)
                self.assertIsNotNone(program_join.lowered_program(store, verified=True))
