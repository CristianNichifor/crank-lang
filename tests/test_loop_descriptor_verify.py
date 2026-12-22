"""Loop-carried reborrows must account for offsets after the first back edge."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, structural, verification
from tools.checks.conformance import checked


SOURCE = """fn use_parts(left: mut []u8, right: []u8) {}
fn advance(data: mut []u8, other: mut []u8, spare: mut []u8, turns: usize) {
    data = other[1..]
    for i in 0..turns {
        data = data[1..]
    }
    let first = data[0..1]
    use_parts(mut spare[0..1], first)
}
fn retreat(data: mut []u8, other: mut []u8, spare: mut []u8, turns: usize) {
    data = other[0..8]
    for i in 0..turns {
        data = data[0..data.len - 1]
        continue
    }
    let last = data[data.len - 1..]
    use_parts(mut spare[8..9], last)
}
fn main() {}
"""


class LoopDescriptorVerificationTests(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            self.ir = checked(path)

    def verify_window(self, name):
        fn = self.ir.functions[name]
        call = next(n for n in nodes(fn.children) if n.kind == "call")
        left = call.children[1].children[0]
        left.children[0] = deepcopy(fn.children[0].children[1].children[0])
        with verification("direct-wasm"):
            structural(self.ir, "reused IR")
            left.children[1].value = 4
            left.children[2].value = 5
            with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint descriptor"):
                structural(self.ir, "reused IR")

    def test_advancing_start_can_overlap_after_multiple_iterations(self):
        self.verify_window("advance")

    def test_receding_end_can_overlap_after_multiple_iterations(self):
        self.verify_window("retreat")
