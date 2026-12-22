"""Returned views keep the offsets and receiver roots of every reachable arm."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import BorrowedDispatch, lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, nodes, structural, verification


SOURCE = """type Counter { value: i32 }
trait Read { fn current(self: ref Self) -> ref i32 }
impl Read for Counter {
    fn current(self: ref Self) -> ref i32 { return ref self.value }
}
fn choose(a: []Counter, b: []Counter, flag: bool) -> []Counter {
    let second = b[1..]
    if flag {
        let first = a[1..]
        return first[1..]
    }
    return second
}
fn inspect(a: []Counter, b: []Counter, flag: bool) {
    let group = choose(a, b, flag)
    let selected = Read.current(group[0])
    print(selected)
}

fn read_parts(writer: mut []u8, input: []u8) {}
fn pick(a: []u8, b: []u8, flag: bool, mode: bool) -> []u8 {
    let rest = a[1..]
    if flag {
        if mode { return rest[1..3] }
        let tail = b[2..]
        return tail[1..tail.len - 1]
    }
    return rest[5..7]
}
fn run(a: mut []u8, b: mut []u8, spare: mut []u8, flag: bool, mode: bool) {
    let chosen = pick(a, b, flag, mode)
    read_parts(mut spare[0..1], chosen)
}
fn redirect(a: mut []u8, first: []u8, b: []u8, flag: bool) -> []u8 {
    if flag { a = b[2..] } else { a = first }
    return a[1..3]
}
fn joined(a: mut []u8, b: mut []u8, spare: mut []u8, flag: bool) {
    mut tmp = [2]u8 { 0, 0 }
    let chosen = redirect(mut tmp, a, b, flag)
    read_parts(mut spare[0..1], chosen)
}
fn forward(a: []u8, b: []u8, flag: bool) -> []u8 {
    let chosen = pick(b, a, flag, true)
    return chosen[1..]
}
fn nested(a: mut []u8, b: mut []u8, spare: mut []u8, flag: bool) {
    let part = forward(a, b, flag)
    read_parts(mut spare[0..1], part)
}
fn main() {}
"""


class BranchingSliceTests(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            self.ir = lower(compile_path(path)[1], borrowed_dispatch=BorrowedDispatch("Read", ("Counter",)))

    def test_returned_receiver_requires_both_possible_sources(self):
        for index in (0, 1):
            with self.subTest(index=index), verification("direct-wasm"):
                ir = deepcopy(self.ir)
                fn = ir.functions["inspect"]
                result = next(n for n in nodes(fn.children) if n.kind == "bind" and n.value == "selected")
                roots = ir.binding_info[result.attrs["binding"]]["origins"]
                roots.remove(fn.attrs["params"][index].attrs["binding"])
                self.assertTrue(roots)
                with self.assertRaisesRegex(IRInvariantError, "omits the receiver origin"):
                    concrete_calls(ir, "reused IR")

    def test_joined_parameter_has_two_possible_definitions(self):
        for index, end in ((1, 1), (2, 3)):
            with self.subTest(index=index), verification("native"):
                ir = deepcopy(self.ir)
                fn = ir.functions["joined"]
                calls = {n.children[0].value: n for n in nodes(fn.children) if n.kind == "call"}
                writer = calls["read_parts"].children[1].children[0]
                argument = calls["redirect"].children[index + 1]
                writer.children[0] = deepcopy(argument)
                writer.children[2].value = end
                structural(ir, "reused IR")
                writer.children[2].value += 1
                with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint descriptor loans"):
                    structural(ir, "reused IR")

    def test_nested_call_maps_reordered_arguments_and_applies_outer_crop_last(self):
        for index, end in ((1, 4), (2, 3)):
            with self.subTest(index=index), verification("native"):
                ir = deepcopy(self.ir)
                fn = ir.functions["nested"]
                calls = {n.children[0].value: n for n in nodes(fn.children) if n.kind == "call"}
                writer = calls["read_parts"].children[1].children[0]
                writer.children[0] = deepcopy(calls["forward"].children[index])
                writer.children[2].value = end
                structural(ir, "reused IR")
                writer.children[2].value += 1
                with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint descriptor loans"):
                    structural(ir, "reused IR")

    def test_each_range_is_checked_in_original_coordinates(self):
        # The two returns of a use [2, 4) and [6, 8). A write in the
        # intervening gap is legal, a write on either side overlaps.
        for index, lo, hi, overlap in ((1, 4, 6, False), (1, 3, 5, True),
                                        (1, 5, 7, True), (2, 0, 3, False), (2, 0, 4, True)):
            with self.subTest(index=index, lo=lo, hi=hi), verification("direct-wasm"):
                ir = deepcopy(self.ir)
                fn = ir.functions["run"]
                calls = {n.children[0].value: n for n in nodes(fn.children) if n.kind == "call"}
                writer = calls["read_parts"].children[1].children[0]
                writer.children[0] = deepcopy(calls["pick"].children[index])
                writer.children[1].value, writer.children[2].value = lo, hi
                if overlap:
                    with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint descriptor loans"):
                        structural(ir, "reused IR")
                else:
                    structural(ir, "reused IR")
