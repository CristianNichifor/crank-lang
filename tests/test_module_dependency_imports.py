"""Private scalar C declarations under linked watch, including global ABI checks."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, native_only_feature_token
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from crank_lang.ir.ir import ProgramIR


LEFT = '''extern "C" fn host_first(x: i32) -> i32;
pub fn first(x: i32) -> i32 { unsafe { return host_first(x) } }
'''
RIGHT = LEFT.replace("first", "second")
ENTRY = '''import left.{first}
import right.{second}
export extern "C" fn combine(x: i32) -> i32 { return second(first(x)) }
'''


class DependencyImports(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.entry, self.left, self.right = (root / name for name in ("main.crk", "left.crk", "right.crk"))
        self.entry.write_text(ENTRY)
        self.left.write_text(LEFT)
        self.right.write_text(RIGHT)
        self.store = module_c.keep(program_join.keep(ModuleStore(self.entry), include_tests=False))
        self.store.entry_exports = self.store.scalar_imports = True
        self.store.dependency_imports = self.store.manifest_inputs = True
        self.enterContext(patch.dict(program_join.COUNTS))

    def test_dependency_enables_pointer_fence_in_already_read_entry(self):
        self.entry.write_text(ENTRY + 'fn raw(p: Ptr(i32)) {}\n')
        with patch.object(self.store, "module", side_effect=AssertionError):
            with self.assertRaisesRegex(WholeProgram, "^C interface$"):
                self.store.check_modules()

    def test_join_order_source_evidence_and_current_link_inputs(self):
        # Split real declarations into synthetic kept modules. The complete
        # lowering and C comparison below runs separately in hosted CI.
        loader = ModuleLoader()
        program = loader.discover(self.entry)
        _, diagnostics = loader.check(program)
        self.assertEqual(diagnostics, [])
        expected = native_only_feature_token(program)
        store = self.store
        store.modules_checked = True
        store.imports = loader.imports
        store.keep_lowered.provenance = False
        for path in (self.entry, self.left, self.right):
            number = store.number(path)
            imports = {fn.value: fn for fn in program.children
                       if fn.token.file == str(path) and fn.attrs.get("foreign")}
            part = Node("program", program.token, children=list(imports.values()))
            ir = ProgramIR(program=part, foreign_functions=imports, source_native_only_token=native_only_feature_token(part))
            ir.binding_starts = {}
            ir.source_folder = ir.source_collections = None
            held = program_join.Kept(ir, number, False, None, path, store)
            reach = (self.left, self.right) if path == self.entry else ()
            store.modules[path] = SimpleNamespace(kept=held, path=path, reach=reach, lowered=ir)
            store.keep_lowered.under[path] = False, None
        for inputs in (("initial",), ("changed",), ()):
            store.c_inputs = inputs
            result = program_join.join(store)
            self.assertEqual([fn.attrs["c_symbol"] for fn in result.foreign_functions.values()],
                             ["host_first", "host_second"])
            self.assertEqual(result.source_native_only_token, expected)
            self.assertEqual(getattr(result, "c_inputs", ()), store.c_inputs)
        store.dependency_imports = False
        self.assertIsNone(program_join.lowered_program(store))

    def test_private_provider_edit_and_restoration(self):
        def compare(symbols):
            program_join.check_program(self.store)
            ir = program_join.verify(self.store)
            self.assertEqual([fn.attrs["c_symbol"] for fn in ir.foreign_functions.values()], symbols)
            result = module_c.emit(self.store)
            self.assertIsNotNone(result)
            self.assertIsNone(module_c.difference(result, module_c.clean(self.store)))
            return result
        original = compare(["host_first", "host_second"])
        self.left.write_text(LEFT.replace("host_first", "host_other"))
        compare(["host_other", "host_second"])
        self.assertEqual(self.store.rechecked, [str(self.left)])
        self.right.write_text("pub fn second(x: i32) -> i32 { return x }\n")
        compare(["host_other"])
        self.left.write_text(LEFT)
        self.right.write_text(RIGHT)
        self.assertIsNone(module_c.difference(original, compare(["host_first", "host_second"])))

    def test_global_symbol_conflicts_require_fresh_diagnostics(self):
        for symbol, conflict in (("host_second", False), ("host_second", True),
                                 ("combine", False), ("main_on_trap", False)):
            with self.subTest(symbol=symbol, conflicting_signature=conflict):
                source = LEFT.replace("host_first", symbol)
                if conflict:
                    source = source.replace("x: i32) -> i32;", "x: bool) -> i32;").replace("host_second(x)", "host_second(x > 0)")
                self.left.write_text(source)
                program_join.check_program(self.store)
                self.assertIsNone(program_join.lowered_program(self.store))
                self.left.write_text(LEFT)
                program_join.check_program(self.store)
                self.assertIsNotNone(program_join.lowered_program(self.store))
