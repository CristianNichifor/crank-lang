"""Joined closure copies and their generic requests after edits to different modules."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore
from tests.test_module_allocator_copies import ALLOCATING, MAIN, PROVIDER


BRIDGE = """import provider.{apply}

pub fn outer(x: i32, f: ref fn(i32) -> i32) -> i32 {
    return apply(x, f)
}

pub fn same(comptime T: Type, x: T) -> T { return x }
"""
CALLER = """import bridge.{outer, same}

pub fn invoke() -> i32 {
    let factor: i32 = 10
    return outer(4, fn [copy factor](value) {
        return outer(value, fn [copy factor](inner) { return same(i32, inner * factor) })
    })
}
"""


class NestedClosureTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.provider, self.bridge = root / "provider.crk", root / "bridge.crk"
        self.caller, self.main = root / "caller.crk", root / "main.crk"
        self.provider.write_text(PROVIDER)
        self.bridge.write_text(BRIDGE)
        self.caller.write_text(CALLER)
        self.main.write_text(MAIN)
        self.store = program_join.keep(ModuleStore(self.main))

    def verify(self, instances=1, constructs=()):
        result = program_join.check_program(self.store)
        self.assertEqual(result.diagnostics, [])
        joined = program_join.verify(self.store)
        self.assertEqual(sum("specialization_identity" in fn.attrs for fn in joined.functions.values()), instances)
        self.assertEqual(sum("apply__closure" in name for name in joined.functions), 2)
        caller = self.store.modules[self.caller]
        invoke = next(f for name, f in caller.imported.items() if caller.stable(name) == "invoke")
        self.assertEqual(invoke.memory.constructs, frozenset(constructs))
        return result.modules

    def test_transitive_allocator_fact_and_nested_capture_repair(self):
        self.verify()
        # The caller imports only the bridge. Neither closure spells the allocator.
        self.provider.write_text(ALLOCATING)
        self.verify(constructs=("system",))
        edited = CALLER.replace("copy factor](inner)", "ref factor](inner)")
        self.caller.write_text(edited)
        self.assertEqual(self.verify(constructs=("system",)), [str(self.caller)])

        self.caller.write_text(edited.replace("ref factor", "ref missing"))
        failed = self.store.check()
        loader = ModuleLoader()
        _, fresh = loader.check(loader.discover(self.main))
        self.assertEqual([d.code for d in failed.diagnostics], ["E235"])
        self.assertEqual(failed.diagnostics, fresh)
        with self.assertRaisesRegex(program_join.Unsupported, "no successful module check"):
            program_join.join(self.store)

        self.caller.write_text(edited.replace("inner * factor", "inner + factor"))
        self.verify(constructs=("system",))
        self.provider.write_text(PROVIDER)
        self.verify()

    def test_late_instance_requested_by_inner_literal_is_removed_on_revert(self):
        self.verify()
        self.assertEqual(self.verify(), [])
        late = CALLER.replace("same(i32, inner * factor)", "same(i32, inner * factor) + (same(u8, 2) as i32)")
        self.caller.write_text(late)
        self.assertEqual(self.verify(instances=2), [str(self.caller)])
        self.assertEqual(self.verify(instances=2), [])
        self.caller.write_text(CALLER)
        self.assertEqual(self.verify(), [str(self.caller)])
