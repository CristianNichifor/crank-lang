"""Allocator effects through scalar calls and closure templates across modules."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore

PROVIDER = """pub fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 {
    return f(adjust(x)) + 1
}

pub fn adjust(x: i32) -> i32 {
    print(x)
    return x
}
"""
ALLOCATING = PROVIDER.replace("return x", "let heap = system_allocator()\n    return x")
CALLER = """import provider.{apply}

pub fn invoke() -> i32 {
    let factor: i32 = 10
    return apply(4, fn [copy factor](value) { return value * factor })
}
"""
MAIN = """import caller.{invoke}

fn main() {
    let heap = system_allocator()
    print(invoke())
}
"""


class ModuleAllocatorCopies(TestCase):
    def test_scalar_summary_retains_default_allocation_from_aggregate_helper(self):
        from crank_lang.incremental.module_cache import differences
        entry = Path(__file__).resolve().parents[1] / "benchmarks/edit-reuse/workload/main.crk"
        report = entry.parent / "report.crk"
        for keeping in (False, True):
            with self.subTest(keeping=keeping):
                store = ModuleStore(entry)
                if keeping:
                    program_join.keep(store)
                    result = program_join.check_program(store)
                else:
                    result = store.check_modules()
                self.assertEqual(result.diagnostics, [])
                module = store.modules[report]
                effects = {module.stable(name): module.facts_of(name)["allocator"]
                           for name in module.forms if module.stable(name) in ("classify", "summarize", "weigh")}
                self.assertTrue(effects["classify"]["allocates_from"])
                self.assertEqual(effects["summarize"], effects["classify"])
                self.assertFalse(effects["weigh"]["allocates_from"])
                if keeping:
                    self.assertEqual(list(differences(store)), [])

    def test_observed_lowering_reuses_the_gate_only_before_drop_insertion(self):
        from crank_lang.frontend.frontend import compile_source
        from crank_lang.ir.ir import lower
        from crank_lang.semantics import arena_provenance as arena

        # A plain helper still needs the gate's answer before taking the
        # empty-summary shortcut. Only an unobserved request should rescan.
        checker = compile_source(PROVIDER)[2]
        observed = []

        def observe(ir, provenance, brands):
            self.assertIsNone(provenance)
            with patch.object(arena, "walk", wraps=arena.walk) as walked:
                observed.append(arena.summaries_without_allocators(ir, ["adjust"]))
                self.assertEqual(walked.call_count, 0)

        ir = lower(checker, _observe=observe)
        with patch.object(arena, "walk", wraps=arena.walk) as walked:
            self.assertEqual(arena.summaries_without_allocators(ir, ["adjust"]), observed[0])
            self.assertTrue(walked.called)

    def test_private_default_allocation_added_and_removed_across_scalar_imports(self):
        with TemporaryDirectory() as folder:
            main, caller, provider = (Path(folder).resolve() / f"{name}.crk" for name in ("main", "caller", "provider"))
            main.write_text("import caller.{invoke}\nfn main() { print(invoke()) }\n")
            caller.write_text("import provider.{adjust}\npub fn invoke() -> i32 { return adjust(4) }\n")
            # Keep the same dependencies even before the buffer operation is added.
            plain = """import "base:mem"
pub fn adjust(x: i32) -> i32 { return helper(x) }
fn helper(x: i32) -> i32 {
    return x
}
"""
            allocating = plain.replace("    return x", """    mut heap = system_allocator()
    let bytes = buffer(u8, mut heap, 4) catch return 0
    return x""")
            for keeping in (False, True):
                store = ModuleStore(main)
                if keeping:
                    program_join.keep(store)
                for source in (plain, allocating, plain):
                    with self.subTest(keeping=keeping, allocating=source == allocating):
                        provider.write_text(source)
                        result = program_join.check_program(store) if keeping else store.check_modules()
                        self.assertEqual(result.diagnostics, [])
                        self.assertEqual(result.modules[-3:], list(map(str, (provider, caller, main))))
                        if keeping:
                            program_join.verify(store)
                            self.assertFalse(store.keep_lowered.provenance)
                        expected = [{"kind": "system", "index": 0, "path": []}] if source == allocating else []
                        for path, function in ((provider, "adjust"), (caller, "invoke")):
                            module = store.modules[path]
                            effects = next(module.facts_of(name)["allocator"] for name in module.forms
                                           if module.stable(name) == function)
                            self.assertEqual(effects["allocates_from"], expected, function)

    def test_check_only_keeps_effects_through_plain_scalar_calls(self):
        with TemporaryDirectory() as folder:
            main, caller, provider = (Path(folder).resolve() / f"{name}.crk" for name in ("main", "caller", "provider"))
            main.write_text(MAIN)
            caller.write_text("import provider.{adjust}\npub fn invoke() -> i32 { return adjust(4) }\n")
            store = ModuleStore(main)
            for constructs in (False, True, False):
                provider.write_text(ALLOCATING if constructs else PROVIDER)
                result = store.check_modules()
                self.assertEqual(result.modules, list(map(str, (provider, caller, main))))
                module = store.modules[caller]
                invoke = next(f for name, f in module.imported.items() if module.stable(name) == "invoke")
                self.assertEqual(invoke.memory.constructs, {"system"} if constructs else set())

    def test_imported_effects_and_local_capture_against_fresh_ir(self):
        with TemporaryDirectory() as folder:
            main, caller, provider = (Path(folder).resolve() / f"{name}.crk" for name in ("main", "caller", "provider"))
            # The entry keeps provenance enabled throughout. Both versions of adjust
            # print so that key policy and host use cannot trigger invalidation.
            main.write_text(MAIN)
            caller.write_text(CALLER)
            store = ModuleStore(main)
            program_join.keep(store)

            def verify(*changed, constructs=()):
                result = program_join.check_program(store)
                self.assertEqual(result.diagnostics, [])
                self.assertEqual(result.modules, list(map(str, changed)))
                module = store.modules[caller]
                invoke = next(f for name, f in module.imported.items() if module.stable(name) == "invoke")
                self.assertEqual(invoke.memory.constructs, frozenset(constructs))
                program_join.verify(store)

            provider.write_text(PROVIDER)
            verify(provider, caller, main)
            provider.write_text(PROVIDER.replace("return x", "return x + 1"))
            verify(provider)
            provider.write_text(ALLOCATING)
            verify(provider, caller, main, constructs=("system",))

            caller.write_text(CALLER.replace("copy factor", "ref factor"))
            verify(caller, constructs=("system",))
            caller.write_text(CALLER.replace("copy factor", "copy missing"))
            failed = store.check()
            self.assertEqual([d.code for d in failed.diagnostics], ["E235"])
            self.assertEqual(failed.diagnostics, ModuleStore(main).check().diagnostics)
            caller.write_text(CALLER.replace("value * factor", "value + factor"))
            verify(caller, constructs=("system",))
            provider.write_text(PROVIDER)
            verify(provider, caller, main)
            caller.write_text(CALLER)
            verify(caller)
