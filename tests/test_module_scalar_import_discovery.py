"""Check the scalar import boundary without building or linking native code."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Ty, native_only_feature_token
from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import WholeProgram
from crank_lang.ir.ir import ProgramIR
from tools.bench.module_edit import ModuleEditSession, _stage


IMPORTS = '''extern "C" fn abs(value: i32) -> i32;
extern "C" fn send_count(n: usize);
'''


class Discovered(Exception):
    """Stop after reading the import graph."""


class ScalarImportDiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"
        self.entry.write_text(IMPORTS)
        self.store = _stage(None, self.entry, scalar_imports=True)

    def discover(self):
        with patch.object(self.store, "module", side_effect=Discovered), self.assertRaises(Discovered):
            self.store.check_modules()
        self.unit = self.store.unit_type(self.store, self.entry, self.store.parsed[self.entry])
        return self.unit.discover(self.entry)

    def refused(self):
        with patch.object(self.store, "module", side_effect=Discovered), self.assertRaisesRegex(WholeProgram, "^C interface$"):
            self.store.check_modules()

    def test_validated_entry_retains_foreign_call_rules(self):
        self.entry.write_text(IMPORTS + "fn main() -> i32 { unsafe { return abs(-1) } }\n")
        program = self.discover()
        _, diagnostics = self.unit.check(program)
        self.assertEqual(diagnostics, [])
        self.assertEqual(native_only_feature_token(program), program.children[1].token)
        for text, code in [('extern "C" fn main() -> i32;', "E210"),
                           (IMPORTS + "fn main() -> i32 { return abs(-1) }", "E211")]:
            with self.subTest(text=text):
                self.entry.write_text(text)
                program = self.discover()
                _, diagnostics = self.unit.check(program)
                self.assertIn(code, [d.code for d in diagnostics])

    def test_unsupported_c_and_nonentry_declarations_fall_back(self):
        for other in ('extern "C" fn read_data(data: []u8);', 'extern "C" fn tick() {}',
                      'extern "C" type Point { x: i32 }', 'extern "C" allocator heap;',
                      'export extern "C" fn adjust(n: i32) -> i32 { return n }'):
            with self.subTest(other=other):
                self.entry.write_text(IMPORTS + other + "\n")
                self.refused()
        self.entry.write_text("import worker.{work}\nfn main() { work() }\n")
        self.entry.with_name("worker.crk").write_text(IMPORTS + "pub fn work() {}\n")
        self.refused()

    def test_pointer_and_task_fence_applies_to_dependencies_on_warm_entry(self):
        self.entry.write_text("import worker.{work}\n" + IMPORTS)
        worker = self.entry.with_name("worker.crk")
        self.store.modules[self.entry] = SimpleNamespace(
            source=self.store.read_file(self.entry)[2], spellings=[("worker", None)],
            lowered=SimpleNamespace(foreign_functions={"abs": object()}))
        for source in ('import "base:ptr"', 'import "base:c"', "type Wrapper { raw: Ptr(u8) }",
                       "fn work(c: task.Executor) {}", "fn work(c: time.Clock) {}",
                       'fn work() { print("//") } type Wrapper { raw: Ptr(u8) }',
                       "fn work() { try task_scope jobs = task.sequential() {} }"):
            with self.subTest(source=source):
                worker.write_text(source + "\n")
                self.refused()

    def test_only_cancellation_polling_can_stay_with_c_imports(self):
        self.entry.write_text(IMPORTS + 'fn poll(c: task.Cancel) -> task.Error!void { try task.check(c) }\n'
                              'fn label() { print("Ptr") } // CFn\n')
        self.discover()
        for changed in ("task.cancel", "task.parallel", "task.scope", "time.now"):
            with self.subTest(changed=changed):
                self.entry.write_text(IMPORTS + f"fn poll(c: task.Cancel) {{ {changed}(c) }}\n")
                self.refused()

    def test_new_import_rechecks_pointer_boundary_of_unchanged_dependency(self):
        worker = self.entry.with_name("worker.crk")
        worker.write_text('import "base:ptr"\npub fn work() {}\n')
        # The previous generation had no foreign declarations. In this
        # generation the entry alone changes how pointers would be lowered.
        self.store.modules[worker] = SimpleNamespace(
            source=self.store.read_file(worker)[2], spellings=[("base:ptr", None)])
        self.entry.write_text("import worker.{work}\n" + IMPORTS)
        self.refused()

    def test_permissions_and_c_inputs_still_need_the_whole_program(self):
        manifest = self.entry.with_name("crank.toml")
        manifest.write_text('[permissions]\nproject = ["extern"]\n')
        self.refused()
        manifest.unlink()

        def linked(*args, c_inputs, **options):
            c_inputs.append(object())

        with patch("crank_lang.frontend.lockfile.check_pinned", side_effect=linked):
            self.refused()

    def test_option_and_profile_do_not_leak_between_stores(self):
        for options in ({}, {"scalar_exports": True}, {"entry_exports": True}):
            self.store = _stage(self.store, self.entry, **options)
            self.refused()
            if options:
                with self.assertRaises(ValueError):
                    ModuleEditSession(scalar_imports=True, **options)
        session = ModuleEditSession(scalar_imports=True)
        with patch.object(session, "_fresh", return_value=None), patch.object(session, "_from_modules", side_effect=AssertionError):
            session.emit(self.entry, profile="freestanding")
            self.assertEqual(session.stats["fallback"], "C interface")

    def test_join_keeps_order_and_precise_native_evidence(self):
        program = self.discover()
        _, diagnostics = self.unit.check(program)
        self.assertEqual(diagnostics, [])
        functions = {fn.value: fn for fn in program.children}
        token = native_only_feature_token(program)
        ir = ProgramIR(program=program, source_native_only_token=token, foreign_functions=functions)
        ir.binding_starts = {}
        ir.source_folder = ir.source_collections = None
        store = self.store
        store.modules_checked = True
        held = program_join.Kept(ir, 0, False, None, self.entry, store)
        store.modules[self.entry] = SimpleNamespace(kept=held, path=self.entry, reach=(), lowered=ir, tasks=False)
        store.keep_lowered.under[self.entry] = store.keep_lowered.provenance, store.keep_lowered.made_at[:5]
        with patch.dict(program_join.COUNTS):
            joined = program_join.join(store)
        self.assertEqual(list(joined.foreign_functions), ["abs", "send_count"])
        self.assertEqual(joined.program.children, list(functions.values()))
        self.assertEqual(joined.source_native_only_token, token)
        self.assertEqual(program_join.difference(joined, deepcopy(joined)), [])
        for change in ("signature", "symbol", "order", "declarations", "token", "link"):
            with self.subTest(change=change):
                wrong = deepcopy(joined)
                if change == "signature": wrong.foreign_functions["abs"].attrs["return"] = Ty("u32")
                if change == "symbol": wrong.foreign_functions["abs"].attrs["c_symbol"] = "m0__abs"
                if change == "order": wrong.foreign_functions = dict(reversed(list(functions.items())))
                if change == "declarations": wrong.program.children.pop()
                if change == "token": wrong.source_native_only_token = replace(token, start=token.start + 1)
                if change == "link": wrong.c_inputs = ("library",)
                self.assertTrue(program_join.difference(joined, wrong))
