"""Reborrow coordinates must follow the actual storage behind slice descriptors."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, structural, verification
from tools.checks.conformance import checked


SOURCE = """type Pair { left: [8]u8, right: [8]u8 }
type Regions { head: mut []u8, tail: []u8 }
fn use_parts(left: mut []u8, right: []u8) {}
fn run(data: mut []u8, other: mut []u8, mid: usize) {
    let alias = data
    let first = alias[1..mid]
    let copy = first
    let final = copy[1..]
    use_parts(mut other[1..], final)
}
fn sample(pair: mut Pair, other: mut []u8) {
    let x = mut pair.left
    let y = x[1..3]
    use_parts(mut other[0..1], y)
}
fn build(data: mut []u8, other: mut []u8) -> Regions {
    let portion = data[1..4]
    return Regions { head: other[0..2], tail: portion[1..] }
}
fn indexed(rows: mut [4]Pair, other: mut []u8, i: usize, j: usize) {
    let portion = rows[i].left[1..4]
    use_parts(mut other[0..1], portion)
    let cursor = j
}
fn redirect(data: mut []u8, other: mut []u8, spare: mut []u8, flag: bool) {
    if flag { data = other }
    let snapshot = data[1..3]
    use_parts(mut spare[0..1], snapshot)
}
type View { items: []u8 }
fn crop(data: []u8) -> []u8 { return data[1..3] }
fn shifted(data: mut []u8, other: mut []u8, spare: mut []u8, flag: bool) {
    if flag { data = other[1..4] }
    let snapshot = data[1..3]
    use_parts(mut spare[0..2], snapshot)
}
fn replaced(other: mut []u8, spare: mut []u8) {
    mut box = View { items: other }
    box = View { items: other[1..3] }
    use_parts(mut spare[0..1], box.items)
}
fn returned(other: mut []u8, spare: mut []u8) {
    let portion = crop(other)
    use_parts(mut spare[0..1], portion)
}
fn trimmed(unused: []u8, data: []u8) -> []u8 {
    let source = data
    let tail = source[1..]
    let middle = tail[2..tail.len - 1]
    let result = middle
    return result
}
fn layered(other: mut []u8, spare: mut []u8, unused: []u8) {
    let portion = trimmed(unused, other)
    use_parts(mut spare[0..3], portion)
}
fn end_part(other: mut []u8, spare: mut []u8, unused: []u8) {
    let portion = trimmed(unused, other)
    use_parts(mut spare[other.len - 1..], portion)
}
fn main() {}
"""


class DescriptorVerificationTests(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            self.ir = checked(path)

    def verify(self, name, overlap):
        with verification("direct-wasm"):
            if not overlap:
                structural(self.ir, "reused IR")
                return
            with self.assertRaisesRegex(IRInvariantError, "function " + name + ": cannot rederive disjoint descriptor"):
                structural(self.ir, "reused IR")

    def test_nested_descriptor_end_preserves_absolute_offset_and_length(self):
        fn = self.ir.functions["run"]
        alias, first = fn.children[:2]
        call = next(n for n in nodes(fn.children) if n.kind == "call")
        left = call.children[1].children[0]
        left.children[0] = deepcopy(alias.children[0])
        left.children[1] = deepcopy(first.children[0].children[2])
        self.verify("run", False)
        left.children[1] = deepcopy(first.children[0].children[1])
        self.verify("run", True)

    def test_field_reborrow_compares_original_projection(self):
        fn = self.ir.functions["sample"]
        call = next(n for n in nodes(fn.children) if n.kind == "call")
        left = call.children[1].children[0]
        left.children[0] = deepcopy(fn.children[0].children[0])
        self.verify("sample", False)
        left.children[2].value = 2
        self.verify("sample", True)

    def test_descriptor_through_independently_indexed_storage(self):
        fn = self.ir.functions["indexed"]
        call = next(n for n in nodes(fn.children) if n.kind == "call")
        left = call.children[1].children[0]
        left.children[0] = deepcopy(fn.children[0].children[0].children[0])
        left.children[0].children[0].children[1] = deepcopy(fn.children[-1].children[0])
        self.verify("indexed", False)
        left.children[2].value = 2
        self.verify("indexed", True)

    def test_branch_redirect_requires_separation_from_both_sources(self):
        fn = self.ir.functions["redirect"]
        call = next(n for n in nodes(fn.children) if n.kind == "call")
        left = call.children[1].children[0]
        left.children[0] = deepcopy(fn.children[0].attrs["body"][0].children[1])
        self.verify("redirect", False)
        left.children[2].value = 2
        self.verify("redirect", True)

    def test_reconstruct_offset_at_assignment_and_return(self):
        for name in ("shifted", "replaced", "returned", "layered"):
            with self.subTest(name=name):
                fn = self.ir.functions[name]
                call = next(n for n in nodes(fn.children) if n.kind == "call" and n.children[0].value == "use_parts")
                left = call.children[1].children[0]
                original = left.children[0]
                left.children[0] = deepcopy(next(n for n in nodes(fn.children) if n.kind == "name" and n.value == "other"))
                self.verify(name, False)
                left.children[2].value += 1
                self.verify(name, True)
                left.children[0] = original

    def test_layered_helper_end_uses_the_inner_length(self):
        fn = self.ir.functions["end_part"]
        call = next(n for n in nodes(fn.children) if n.kind == "call" and n.children[0].value == "use_parts")
        left = call.children[1].children[0]
        original = deepcopy(fn.children[0].children[0].children[2])
        left.children[0] = original
        left.children[2].children[0] = deepcopy(original)
        self.verify("end_part", False)
        left.children[1].children[1].value = 2
        self.verify("end_part", True)

    def test_stored_view_fields_share_descriptor_coordinates(self):
        fn = self.ir.functions["build"]
        record = next(n for n in nodes(fn.children) if n.kind == "record")
        left = record.attrs["fields"]["head"]
        left.children[0] = deepcopy(fn.children[0].children[0].children[0])
        self.verify("build", False)
        left.children[2].value = 3
        self.verify("build", True)
