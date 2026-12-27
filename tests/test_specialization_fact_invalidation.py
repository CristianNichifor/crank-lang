"""A provider's inferred backing fact can change under stable declarations."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from crank_lang.frontend.modules import compile_path
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.ir.ir import lower
from tools.profiling.trace_kv_specialization import trace_check

PROVIDER = """pub fn pick(a: []u8, b: []u8) -> []u8 {
    return a
}

pub fn choose(comptime start: usize, a: []u8, b: []u8) -> []u8 {
    let chosen = pick(a, b)
    return chosen[start..]
}
"""
IMPORTER = """import provider.{choose}

pub fn first(a: []u8, b: []u8) -> []u8 {
    return choose(0, a, b)
}
"""
MAIN = """import importer.{first}

fn main() {
    print(first(view("a"), view("b")).len)
}
"""


class SpecializationFactInvalidationTests(TestCase):
    def test_imported_backing_change_rechecks_generic_caller(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            provider, importer, entry = (root / name for name in ("provider.crk", "importer.crk", "main.crk"))
            provider.write_text(PROVIDER, encoding="utf-8")
            importer.write_text(IMPORTER, encoding="utf-8")
            entry.write_text(MAIN, encoding="utf-8")
            store = ModuleStore(entry)

            def observe(current):
                report = trace_check(current, importer)
                self.assertIsNone(report["diagnostic"])
                recorded, = report["imported_memory_reads"]
                self.assertEqual(recorded["callee"], "pick")
                self.assertIn("choose", recorded["instance"])
                module = current.modules[importer]
                first = next(name for name in module.imported if module.stable(name) == "first")
                return recorded, module.imported[first].origins

            baseline, before_origins = observe(store)
            provider.write_text(PROVIDER.replace("return a", "return b"), encoding="utf-8")
            changed, after_origins = observe(store)
            self.assertEqual(store.rechecked, list(map(str, (provider, importer, entry))))
            self.assertEqual(changed["declaration_sha256"], baseline["declaration_sha256"])
            self.assertEqual(changed["instance"], baseline["instance"])
            self.assertNotEqual(changed["memory"]["result_backing"], baseline["memory"]["result_backing"])
            self.assertEqual(before_origins, (0,))
            self.assertEqual(after_origins, (1,))
            self.assertEqual(observe(ModuleStore(entry)), (changed, after_origins))

            _, checker, diagnostics, _ = compile_path(entry)
            self.assertFalse(diagnostics)
            first, = (function for function in lower(checker).functions.values()
                      if function.token.file == str(importer) and function.value.endswith("__first"))
            self.assertEqual(tuple(first.attrs["return_origins"]), after_origins)

            provider.write_text(PROVIDER, encoding="utf-8")
            self.assertEqual(observe(store), (baseline, before_origins))
