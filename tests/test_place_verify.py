"""Simultaneous loans must remain disjoint after concrete lowering."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, structural, verification
from tools.checks.conformance import checked


FIXTURES = Path(__file__).parent / "fixtures"


class PlaceVerificationTests(unittest.TestCase):
    def load(self, fixture="guarded"):
        with verification("native"):
            return checked(FIXTURES / f"{fixture}-subslices.crk")

    def rejects(self, ir, name):
        with verification("native"), self.assertRaises(IRInvariantError) as error:
            structural(ir, "reuse")
        diagnostic = error.exception.diagnostic
        self.assertIn(f"reuse [native], function {name}: cannot rederive disjoint subslice loans",
                      diagnostic.message)
        self.assertEqual(diagnostic.code, "I001")

    def test_checked_splits_keep_guard_scope_copies_and_deferred_lengths(self):
        for fixture in ("guarded", "affine"):
            ir = self.load(fixture)
            with verification("wasm"):
                structural(deepcopy(ir), "reuse")

    def test_reversed_guard_cannot_authorize_sibling_loans(self):
        ir = self.load()
        condition = ir.functions["ordered"].children[0].children[0]
        condition.value = ">="
        self.rejects(ir, "ordered")

    def test_weakened_strict_step_breaks_transitive_guard(self):
        ir = self.load()
        condition = next(n for n in nodes(ir.functions["across"].children) if n.kind == "if")
        condition.children[0].value = "<="
        self.rejects(ir, "across")

    def test_record_field_overlap_despite_preserved_annotations(self):
        ir = self.load()
        record = next(n for n in nodes(ir.functions["split_copy"].children) if n.kind == "record")
        self.assertTrue(record.attrs["apart_fields"])
        head, tail = record.attrs["fields"].values()
        tail.children[1] = deepcopy(head.children[1])
        self.rejects(ir, "split_copy")

    def test_read_only_middle_argument_overlaps_write_without_annotations(self):
        ir = self.load("affine")
        call = next(n for n in nodes(ir.functions["frame"].children) if n.kind == "call")
        left, middle = call.children[1:3]
        middle.children[1] = deepcopy(left.children[0].children[1])
        for arg in call.children[1:]:
            arg.attrs.pop("disjoint_subslice", None)
            arg.attrs.pop("subslice_span", None)
        self.rejects(ir, "frame")

    def test_projected_loans_use_the_entire_field_path(self):
        with TemporaryDirectory() as folder, verification("native"):
            source = Path(folder) / "main.crk"
            source.write_text("""type Rows { first: [4]u8, second: [4]u8 }
type Packet { rows: Rows }
fn stamp(left: mut []u8, right: mut []u8) {}
fn send(packet: mut Packet) {
    stamp(mut packet.rows.first[0..2], mut packet.rows.second[1..3])
}
fn main() {}
""")
            ir = checked(source)
        call = next(n for n in nodes(ir.functions["send"].children) if n.kind == "call")
        right = call.children[2].children[0]
        right.children[0].value = "first"
        self.rejects(ir, "send")
        # Adjacent checked spans of the very same array are independent.
        right.children[1].value = 2
        with verification("native"):
            structural(ir, "reuse")

    def test_exclusive_argument_cannot_overlap_a_whole_record_or_sibling(self):
        with TemporaryDirectory() as folder, verification("native"):
            source = Path(folder) / "main.crk"
            source.write_text("""type Pair { left: i32, right: i32 }
fn update(a: mut i32, b: mut i32) {}
fn observe(a: mut i32, b: ref Pair) {}
fn send(pair: mut Pair, other: ref Pair) {
    update(mut pair.left, mut pair.right)
    observe(mut pair.left, ref other)
}
fn main() {}
""")
            ir = checked(source)
        for callee in ("update", "observe"):
            with self.subTest(callee=callee), verification("native"):
                altered = deepcopy(ir)
                call = next(n for n in nodes(altered.functions["send"].children)
                            if n.kind == "call" and n.children[0].value == callee)
                first = call.children[1].children[0]
                if callee == "update":
                    call.children[2].children[0] = deepcopy(first)
                else:
                    # Preserve the lowered dereference of the shared argument.
                    call.children[2].children[0].children[0] = deepcopy(first.children[0])
                with self.assertRaisesRegex(IRInvariantError, "exclusive call argument overlaps"):
                    structural(altered, "reuse")
