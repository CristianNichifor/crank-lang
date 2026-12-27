"""Dedicated closure copies remain distinct across sibling module edits."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emission_fragments import CEmission
from crank_lang.incremental import module_c
from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
from tools.bench.module_edit import ModuleEditSession


APPLY = """pub fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 {
    return f(x) + 1
}
"""
LEFT = """import helper.{apply}

pub fn left() -> i32 {
    return apply(3, fn (value) { return value + 2 })
}
"""
RIGHT = """import helper.{apply}

pub fn right() -> i32 {
    let factor: i32 = 10
    return apply(4, fn [copy factor](value) { return value * factor })
}
"""
MAIN = """import left.{left}
import right.{right}

fn main() {
    print(left())
    print(right())
}
"""
C_EXPORT = """
export extern "C" fn scalar_adjust(value: i32) -> i32 {
    return value + 1
}
"""


class ModuleClosureCopyTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.entry = root / "main.crk"
        self.helper = root / "helper.crk"
        self.left = root / "left.crk"
        self.right = root / "right.crk"
        for path, source in ((self.entry, MAIN), (self.helper, APPLY),
                             (self.left, LEFT), (self.right, RIGHT)):
            path.write_text(source)
        self.session = ModuleEditSession()
        self.addCleanup(self.session.close)

    def assert_fresh_bundle(self, result):
        ir = compile_fresh_stable(self.entry)
        backend = CBackend(ir)
        source, manifest = backend.generate()
        expected = CEmission(source, manifest, backend.native_header,
                             backend.native_modules, backend.native_entry, 0, 0)
        self.assertIsNone(module_c.difference(result, expected))
        return ir

    def compile_modules(self):
        result = self.session.compile(self.entry)
        self.assertIsNone(self.session.stats["fallback"])
        self.assertIs(self.session.verify_ir(result.ir), result.ir)
        self.assert_fresh_bundle(result)
        copies = [function for name, function in result.ir.functions.items()
                  if "apply__closure" in name]
        self.assertEqual(len(copies), 2)
        self.assertEqual(sorted(len(function.attrs["params"]) for function in copies), [1, 2])
        return result

    def test_sibling_copies_follow_caller_and_template_edits(self):
        before = self.compile_modules()
        previous_right = self.session.published()[1][self.right]

        self.left.write_text(LEFT.replace("value + 2", "value + 7"))
        edited = self.compile_modules()
        self.assertNotEqual(edited.source, before.source)
        self.assertIs(self.session.published()[1][self.right], previous_right)

        warm = self.compile_modules()
        self.assertEqual(self.session.stats["checked"], 0)
        self.assertIsNone(module_c.difference(warm, edited))

        self.helper.write_text(APPLY.replace("f(x) + 1", "f(x) + 5"))
        changed_template = self.compile_modules()
        self.assertNotEqual(changed_template.source, edited.source)
        self.assertIsNot(self.session.published()[1][self.right], previous_right)

        self.helper.write_text(APPLY)
        self.left.write_text(LEFT)
        restored = self.compile_modules()
        self.assertIsNone(module_c.difference(restored, before))

    def test_fresh_fallback_preserves_closure_copies_and_module_cache(self):
        before = self.compile_modules()
        published = self.session.published()

        self.entry.write_text(MAIN + C_EXPORT)
        fallback = self.session.compile(self.entry)
        self.assertEqual(self.session.stats, {
            "checked": 0, "reused": 0, "fallback": "C interface",
        })
        fresh = self.assert_fresh_bundle(fallback)
        self.assertEqual(canonical_ir_sha256(fallback.ir), canonical_ir_sha256(fresh))
        for previous, current in zip(published, self.session.published(), strict=True):
            self.assertIs(current, previous)

        self.entry.write_text(MAIN)
        restored = self.compile_modules()
        self.assertEqual(self.session.stats["checked"], 0)
        self.assertIsNone(module_c.difference(restored, before))
