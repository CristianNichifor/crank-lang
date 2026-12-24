"""Finite recursive and imported field crops are checked at each use."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_unit
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.ir.descriptor_results import projection_summary
from crank_lang.ir.ir import _lower_owned_fresh
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, structural, verification
from tools.checks.conformance import checked


LIB = """pub type Pair { left: []u8, right: []u8 }
pub fn make(a: []u8, b: []u8, n: usize) -> Pair {
    if n == 0 { return Pair { left: a[0..2], right: b[3..5] } }
    return make(a, b, n - 1)
}
"""
APP = """fn use_parts(writer: mut []u8, reader: []u8) {}
fn project(data: mut []u8, spare: mut []u8, n: usize) {
    let pair = make(data, data, n)
    use_parts(mut spare[0..2], pair.right)
}
fn main() {}
"""


class ProjectionSummaryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.main = self.root / "main.crk"

    def check_calls(self, ir):
        calls = [node for node in nodes(ir.functions["project"].children) if node.kind == "call"]
        writer = calls[-1].children[1].children[0]
        writer.children[0] = deepcopy(calls[0].children[1])
        structural(ir, "reused IR")
        writer.children[1].value, writer.children[2].value = 4, 5
        with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint"):
            structural(ir, "reused IR")

    def test_recursive_result_selects_the_right_field(self):
        self.main.write_text(LIB + APP)
        with verification("native"):
            ir = checked(self.main)
            self.assertEqual(projection_summary(ir, "make"),
                             ((("left",), 0, (), 0, 2), (("right",), 1, (), 3, 5)))
            self.check_calls(ir)

    def test_recursion_permuting_parameters_keeps_both_origins(self):
        self.main.write_text(LIB.replace("return make(a, b", "return make(b, a") + APP)
        with verification("native"):
            ir = checked(self.main)
            self.assertEqual([row[1] for row in projection_summary(ir, "make") if row[0] == ("right",)], [0, 1])

    def test_expanding_recursive_offsets_do_not_publish_a_partial_summary(self):
        self.main.write_text(LIB.replace("return make(a, b", "return make(a[1..], b") + APP)
        with verification("native"):
            self.assertEqual(projection_summary(checked(self.main), "make"), ())

    def test_imported_crops_and_cache_invalidation(self):
        lib = self.root / "lib.crk"
        lib.write_text(LIB)
        self.main.write_text("import lib.{make, Pair}\n" + APP)
        store = ModuleStore(self.main)
        captures = []

        def observe(checker, **options):
            ir = _lower_owned_fresh(checker, **options)
            if ir.imported:
                captures.append(ir)
            return ir

        with verification("native"), patch.object(module_unit, "_lower_owned_fresh", observe):
            store.check_modules()
            self.check_calls(captures[-1])
            lib.write_text(LIB.replace("3..5", "2..6"))
            store.check_modules()
            self.assertEqual(len(captures), 2)
            ir = captures[-1]
            name = next(key for key in ir.imported if key.endswith("__make"))
            facts = ir.imported[name]
            self.assertIn((("right",), 1, (), 2, 6), facts.projections)
            ir.imported[name] = replace(facts, projections=((("right",), 2, (), 2, 6),))
            with self.assertRaisesRegex(IRInvariantError, "invalid returned descriptor"):
                structural(ir, "reused IR")
