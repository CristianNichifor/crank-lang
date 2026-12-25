"""Returned descriptors retain their original backing through recursion and records."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, structural, verification
from tools.checks.conformance import checked


SOURCE = """type Pair { left: []u8, right: []u8 }
type Box { pair: Pair }
fn use_parts(writer: mut []u8, reader: []u8) {}
fn descend(data: []u8, n: usize) -> []u8 {
    if n == 0 { return data[0..1] }
    return descend(data[1..], n - 1)
}
fn recursive(data: mut []u8, spare: mut []u8, n: usize) {
    let section = descend(data[2..8], n)
    use_parts(mut spare[0..2], section)
}
fn wrap(a: []u8, b: []u8) -> Box {
    let part = Pair { left: a[1..4], right: b[3..6] }
    return Box { pair: part }
}
fn forward(x: Box) -> Box { return x }
fn nested(data: mut []u8, spare: mut []u8) {
    let box = wrap(data, data)
    let first = forward(box)
    let copy = forward(first)
    use_parts(mut spare[0..2], copy.pair.right)
}
fn ping(a: []u8, b: []u8, unused: []u8, n: usize) -> []u8 {
    if n == 0 { return same(a, unused) }
    return pong(b, a, unused, n - 1)
}
fn pong(a: []u8, b: []u8, unused: []u8, n: usize) -> []u8 {
    if n == 0 { return b }
    return ping(a, b, unused, n - 1)
}
fn same(a: []u8, unused: []u8) -> []u8 {
    let kept = a
    if unused.len == 0 { return a }
    return kept
}
fn mutual(data: mut []u8, spare: mut []u8, n: usize) {
    let section = ping(data[0..2], data[2..4], data[4..6], n)
    let again = ping(same(same(same(section, section), section), section), section, section, n)
    use_parts(mut spare[0..2], ping(same(again, again), again, again, n))
}
fn main() {}
"""


class RecursiveDescriptorTests(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            self.ir = checked(path)

    def verify_window(self, name, lo, hi, overlap):
        fn = self.ir.functions[name]
        calls = {n.children[0].value: n for n in nodes(fn.children) if n.kind == "call"}
        writer = calls["use_parts"].children[1].children[0]
        data = calls["wrap"].children[1] if name == "nested" else calls["descend"].children[1].children[0]
        writer.children[0] = deepcopy(data)
        writer.children[1].value, writer.children[2].value = lo, hi
        with verification("direct-wasm"):
            if overlap:
                with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint descriptor loans"):
                    structural(self.ir, "reused IR")
            else:
                structural(self.ir, "reused IR")

    def test_recursive_range_includes_later_calls(self):
        for lo, hi, overlap in ((0, 2, False), (8, 9, False), (2, 3, True), (7, 8, True)):
            with self.subTest(lo=lo):
                self.verify_window("recursive", lo, hi, overlap)

    def test_forwarded_nested_record_keeps_selected_field(self):
        for lo, hi, overlap in ((0, 3, False), (6, 8, False), (2, 4, True), (5, 6, True)):
            with self.subTest(lo=lo):
                self.verify_window("nested", lo, hi, overlap)

    def test_mutual_recursion_lends_only_what_a_result_can_return(self):
        fn = self.ir.functions["mutual"]
        calls = [node for node in nodes(fn.children) if node.kind == "call"]
        lent = next(node for node in calls if node.children[0].value == "ping").children[1:4]
        writer = next(node for node in calls if node.children[0].value == "use_parts").children[1].children[0]
        writer.children[0] = deepcopy(lent[0].children[0])
        for lo, hi, overlap in ((0, 1, True), (2, 3, True), (4, 5, False)):
            writer.children[1].value, writer.children[2].value = lo, hi
            with self.subTest(lo=lo), verification("native"):
                if overlap:
                    with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint descriptor loans"):
                        structural(self.ir, "reused IR")
                else:
                    structural(self.ir, "reused IR")

    def test_immediate_record_projection_follows_the_call(self):
        fn = self.ir.functions["nested"]
        calls = [node for node in nodes(fn.children) if node.kind == "call"]
        with verification("native"):
            reader = calls[-1].children[2]
            reader.children[0].children[0] = deepcopy(calls[0])
            self.verify_window("nested", 2, 4, True)

    def test_imported_view_uses_its_interface_lender_and_enclosing_range(self):
        from unittest.mock import patch
        from crank_lang.incremental import module_unit
        from crank_lang.incremental.module_store import ModuleStore
        from crank_lang.ir.ir import _lower_owned_fresh

        def capture(checker, **options):
            ir = _lower_owned_fresh(checker, **options)
            if ir.imported:
                self.ir = ir
            return ir

        with TemporaryDirectory() as folder, verification("native"), patch.object(module_unit, "_lower_owned_fresh", capture):
            root = Path(folder)
            (root / "lib.crk").write_text("pub fn tail(data: []u8) -> []u8 { return data[1..] }")
            path = root / "main.crk"
            path.write_text("""import lib.{tail}
fn use_parts(writer: mut []u8, reader: []u8) {}
fn external(data: mut []u8, spare: mut []u8) {
    let section = tail(data[2..8])
    use_parts(mut spare[0..2], section[0..1])
}
fn main() {}
""")
            ModuleStore(path).check_modules()
            fn = self.ir.functions["external"]
            calls = [n for n in nodes(fn.children) if n.kind == "call"]
            writer = calls[-1].children[1].children[0]
            writer.children[0] = deepcopy(calls[0].children[1].children[0])
            structural(self.ir, "reused IR")
            writer.children[1].value, writer.children[2].value = 3, 4
            with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint descriptor loans"):
                structural(self.ir, "reused IR")
