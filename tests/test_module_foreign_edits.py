"""Hosted entry imports across edits, failed requests and return to ordinary Crank."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, reject_foreign_features
from crank_lang.incremental import module_c
from tools.bench.edit_support import compile_fresh_stable
from tools.bench.module_edit import ModuleEditSession


WORKER = 'pub fn bias(n: i32) -> i32 { return n + 1 }\n'
USE = 'import worker.{bias}\n'
VALUE = 'extern "C" fn host_value(n: i32) -> i32;\n'
NOTIFY = 'extern "C" fn host_notify(n: i32);\n'
MAIN = '''fn main() {
    unsafe {
        let n = host_value(bias(3))
        host_notify(n)
    }
}
'''
ENTRY = USE + VALUE + NOTIFY + MAIN


class ForeignEditTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        folder = Path(root.name).resolve()
        self.entry = folder / 'main.crk'
        self.worker = folder / 'worker.crk'
        self.entry.write_text(ENTRY)
        self.worker.write_text(WORKER)
        self.session = ModuleEditSession(scalar_imports=True)
        self.addCleanup(self.session.close)

    def check_ir(self, ir):
        self.assertIsNone(self.session.stats['fallback'])
        self.assertIs(self.session.verify_ir(ir), ir)
        fresh = compile_fresh_stable(self.entry)
        self.assertEqual(ir.source_native_only_token, fresh.source_native_only_token)
        self.assertEqual(list(ir.foreign_functions), list(fresh.foreign_functions))
        if fresh.foreign_functions:
            # Join must preserve the same diagnostic site, even when two
            # declarations swap order or move without changing the ABI.
            with self.assertRaises(Fault) as caught:
                reject_foreign_features(ir, 'wasm')
            self.assertEqual(caught.exception.diagnostic.code, 'E212')
            self.assertEqual(caught.exception.diagnostic.token, fresh.source_native_only_token)
        else:
            reject_foreign_features(ir, 'wasm')

    def check_bundle(self, result):
        self.assertIsNone(self.session.stats['fallback'])
        store, _, cache = self.session.published()
        self.assertEqual(result.body_hits, 0)
        self.assertFalse(cache.fragments)
        self.assertIsNone(module_c.difference(result, module_c.clean(store)))

    def compile(self):
        result = self.session.compile(self.entry)
        self.check_ir(result.ir)
        self.check_bundle(result)
        return result

    def test_move_reorder_rename_and_restore(self):
        cold = self.compile()
        self.assertEqual(list(cold.ir.foreign_functions), ['host_value', 'host_notify'])
        self.assertIsNone(module_c.difference(cold, self.compile()))
        self.assertEqual(self.session.stats['checked'], 0)

        self.entry.write_text(USE + '// insertion\n' + VALUE + NOTIFY + MAIN)
        moved = self.session.lower(self.entry)
        self.check_ir(moved)
        self.assertNotEqual(cold.ir.source_native_only_token, moved.source_native_only_token)
        self.check_bundle(self.session.emit(self.entry))

        # The foreign ABI can change while all C symbols stay put.
        self.entry.write_text(ENTRY.replace('host_notify(n: i32)', 'host_notify(n: bool)')
                                   .replace('host_notify(n)', 'host_notify(n > 0)'))
        changed = self.compile()
        self.assertNotEqual(cold.source, changed.source)
        self.assertEqual(changed.ir.foreign_functions['host_notify'].attrs['params'][0].attrs['type'].name, 'bool')
        self.assertEqual(cold.ir.foreign_functions['host_notify'].attrs['params'][0].attrs['type'].name, 'i32')

        self.entry.write_text((USE + NOTIFY + VALUE + MAIN).replace('host_value', 'next_value'))
        renamed = self.compile()
        self.assertEqual(list(renamed.ir.foreign_functions), ['host_notify', 'next_value'])
        self.assertNotEqual(cold.source, renamed.source)
        self.assertEqual(list(cold.ir.foreign_functions), ['host_value', 'host_notify'])

        self.entry.write_text(ENTRY)
        self.assertIsNone(module_c.difference(cold, self.compile()))

    def test_private_dependency_edit_then_unjoinable_import(self):
        cold = self.compile()
        self.worker.write_text(WORKER.replace('+ 1', '+ 2'))
        changed = self.compile()
        self.assertNotEqual(cold.source, changed.source)
        self.assertGreater(self.session.stats['reused'], 0)

        # Only the dependency changes. Its public Crank signature is unchanged,
        # but the new foreign declaration must take the entire program off this path.
        prior = self.session.published()
        self.worker.write_text('extern "C" fn external_bias(n: i32) -> i32;\n'
                               'pub fn bias(n: i32) -> i32 { unsafe { return external_bias(n) } }\n')
        fallback = self.session.compile(self.entry)
        self.assertEqual(self.session.stats, {'fallback': 'C interface', 'checked': 0, 'reused': 0})
        self.assertIsNone(module_c.difference(fallback, module_c.clean(prior[0])))
        for before, after in zip(prior, self.session.published(), strict=True):
            self.assertIs(before, after)
        self.worker.write_text(WORKER)
        self.assertIsNone(module_c.difference(cold, self.compile()))

    def test_reject_repair_remove_and_reintroduce(self):
        cold = self.compile()
        prior = self.session.published()
        self.entry.write_text(USE + VALUE + 'fn main() { print(host_value(bias(3))) }\n')
        with self.assertRaises(Fault) as actual:
            self.session.compile(self.entry)
        with self.assertRaises(Fault) as expected:
            compile_fresh_stable(self.entry)
        self.assertEqual(actual.exception.diagnostic, expected.exception.diagnostic)
        self.assertEqual(actual.exception.diagnostic.code, 'E211')
        for before, after in zip(prior, self.session.published(), strict=True):
            self.assertIs(before, after)

        self.entry.write_text(USE + 'fn main() { print(bias(3)) }\n')
        ordinary = self.session.compile(self.entry)
        self.check_ir(ordinary.ir)
        self.assertFalse(ordinary.ir.foreign_functions)
        self.assertIsNone(ordinary.ir.source_native_only_token)
        self.assertIsNone(module_c.difference(ordinary, module_c.clean(self.session.published()[0])))
        self.entry.write_text(ENTRY)
        self.assertIsNone(module_c.difference(cold, self.compile()))
