"""Recheck indexed projections after lowering, independently of frontend annotations."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, structural, verification
from tools.checks.conformance import checked


SOURCE = """
type Row { a: i32, b: i32, items: [4]u8, spare: [4]u8 }
type Packet { left: [3]Row, right: [3]Row }
fn stamp(left: mut []u8, right: mut []u8) {}
fn write(left: mut i32, right: mut i32) {}
fn read(left: mut Row, right: []u8) {}
fn observe(left: mut i32, right: ref Row) {}
fn send(packet: mut Packet, other: ref Packet, i: usize, j: usize) {
    let endpoint = packet.left[i].items.len - 2
    stamp(mut packet.left[i].items[0..2], mut packet.right[j].items[1..3])
    write(mut packet.left[i].a, mut packet.right[j].a)
    read(mut packet.left[i], packet.right[j].items[0..2])
    observe(mut packet.left[i].a, ref other.right[j])
}
fn main() {}
"""


class IndexedLoanTests(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            self.ir = checked(path)
        self.calls = {n.children[0].value: n for n in nodes(self.ir.functions["send"].children)
                      if n.kind == "call"}

    def verify(self):
        with verification("direct-wasm"):
            structural(self.ir, "reused IR")

    def test_indices_cannot_separate_writers(self):
        call = self.calls["write"]
        right = call.children[2].children[0]
        right.children[0].children[0].value = "left"
        # left[i] and left[j] can coincide. A sibling reached after the
        # index also stays under the exclusive loan.
        for field in ("a", "b"):
            with self.subTest(field=field):
                right.value = field
                with self.assertRaisesRegex(IRInvariantError, "exclusive call argument overlaps"):
                    self.verify()

    def test_indexed_parent_overlaps_exclusive_field(self):
        call = self.calls["observe"]
        row = call.children[2].children[0].children[0]
        row.children[0] = deepcopy(call.children[1].children[0].children[0].children[0])
        with self.assertRaisesRegex(IRInvariantError, "exclusive call argument overlaps"):
            self.verify()

    def test_subslice_endpoints_must_still_separate_if_indices_coincide(self):
        self.verify()
        right = self.calls["stamp"].children[2].children[0]
        right.children[0].children[0].children[0].value = "left"
        with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint subslice loans"):
            self.verify()
        right.children[1].value = 2
        self.verify()

    def test_readonly_slice_overlaps_indexed_writer(self):
        right = self.calls["read"].children[2]
        right.children[0].children[0].children[0].value = "left"
        with self.assertRaisesRegex(IRInvariantError, "exclusive call argument overlaps"):
            self.verify()

    def test_sibling_arrays_after_index_keep_the_same_loan(self):
        right = self.calls["stamp"].children[2].children[0]
        right.children[0].children[0].children[0].value = "left"
        right.children[0].value = "spare"
        with self.assertRaisesRegex(IRInvariantError, "cannot separate indexed subslice projections"):
            self.verify()

    def test_fixed_array_length_endpoint_on_indexed_storage(self):
        left, right = (arg.children[0] for arg in self.calls["stamp"].children[1:])
        left.children[2] = deepcopy(self.ir.functions["send"].children[0].children[0])
        right.children[0].children[0].children[0].value = "left"
        right.children[1].value = 2
        self.verify()
        right.children[1].value = 1
        with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint subslice loans"):
            self.verify()
