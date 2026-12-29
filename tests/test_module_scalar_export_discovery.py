"""Entry C export discovery and header checks, before lowering or emission."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.incremental.module_store import WholeProgram
from tools.bench.module_edit import ModuleEditSession, _stage


SCALAR = 'export extern "C" fn adjust(n: i32) -> i32 { return n + 1 }\n'


class Discovered(Exception):
    """Stop the store after parsing all imports."""


class ScalarExportDiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "count-items.crk"
        self.entry.write_text(SCALAR)
        self.store = _stage(None, self.entry, scalar_exports=True)

    def discover(self):
        store = self.store
        with patch.object(store, "module", side_effect=Discovered), self.assertRaises(Discovered):
            store.check_modules()
        self.unit = store.unit_type(store, self.entry, store.parsed[self.entry])
        return self.unit.discover(self.entry)

    def refused(self):
        with patch.object(self.store, "module", side_effect=Discovered), self.assertRaisesRegex(WholeProgram, "^C interface$"):
            self.store.check_modules()

    def test_only_exports_acquire_the_entry_stem(self):
        self.entry.write_text(SCALAR + 'export extern "C" fn keep_bit(bit: bool) -> bool { return bit }\n')
        program = self.discover()
        self.assertEqual(program.attrs["c_library"], "count_items")
        self.assertEqual([fn.attrs["c_export"] for fn in program.children], ["adjust", "keep_bit"])
        self.entry.write_text(SCALAR.replace('export extern "C" ', ''))
        self.assertNotIn("c_library", self.discover().attrs)

    def test_header_collision_uses_the_real_entry_stem(self):
        self.entry.write_text(SCALAR.replace("adjust", "count_items_on_trap"))
        program = self.discover()
        _, diagnostics = self.unit.check(program)
        self.assertEqual([d.code for d in diagnostics], ["E325"])
        self.assertIn("count_items_on_trap", diagnostics[0].message)
        self.assertIn("trap hook", diagnostics[0].message)

    def test_imported_symbol_and_mixed_c_declarations_are_refused(self):
        self.entry.with_name("worker.crk").write_text(SCALAR)
        self.entry.write_text('import worker.{adjust}\nfn main() { print(adjust(1)) }\n')
        self.refused()
        for other in ('extern "C" fn read_value() -> i32;', 'extern "C" fn callback() -> i32 { return 1 }',
                      'extern "C" type Handle;', 'extern "C" allocator heap;'):
            with self.subTest(other=other):
                self.entry.write_text(SCALAR + other + "\n")
                self.refused()

    def test_only_scalar_values_on_both_sides(self):
        for signature in ("(n: []u8) -> i32", "(n: mut i32) -> i32", "(n: ref i32) -> i32",
                          "(host: Host) -> i32", "(comptime n: i32) -> i32", "() -> Error!i32",
                          "() -> void", "() -> i32 using IO"):
            with self.subTest(signature=signature):
                self.entry.write_text('export extern "C" fn check_value' + signature + ' {}\n')
                self.refused()

    def test_permission_table_invalidates_a_previously_admitted_file(self):
        self.discover()
        self.store.modules[self.entry] = SimpleNamespace(source=self.store.texts[self.entry], spellings=[])
        self.entry.with_name("crank.toml").write_text("[permissions]\nproject = []\n")
        self.refused()

    def test_changing_mode_cannot_reuse_already_admitted_spellings(self):
        self.discover()
        self.store.modules[self.entry] = SimpleNamespace(source=self.store.texts[self.entry], spellings=[])
        self.store = _stage(self.store, self.entry)
        self.refused()

    def test_default_and_nonhosted_sessions_keep_the_whole_program_path(self):
        for enabled, profile in ((False, "hosted"), (True, "freestanding")):
            session = ModuleEditSession(scalar_exports=enabled)
            with patch.object(session, "_fresh", return_value=None) as fresh, \
                    patch.object(session, "_from_modules", side_effect=AssertionError):
                session.emit(self.entry, profile=profile)
                fresh.assert_called_once_with(self.entry, profile, "emit")
                self.assertEqual(session.stats["fallback"], "C interface")
