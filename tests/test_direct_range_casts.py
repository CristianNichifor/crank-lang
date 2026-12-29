"""Only the generated upward step preserves the lower bound across iterations."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import FunctionEmitter
from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Node, Ty
from tools.checks.conformance import checked


def integer(kind, value):
    return Node(kind, None, value, attrs={"resolved": Ty("i64")})


class RangeCastTests(unittest.TestCase):
    def setUp(self):
        self.emitter = FunctionEmitter(None, Node("fn", None, attrs={"params": []}))
        self.index = integer("name", "i")

    def bind(self, slot, start, *, index=True):
        binding = Node("bind", None, "i", [start], {"resolved": Ty("i64"), "mutable": True, "loop_index": index})
        self.emitter.remember_range(binding, slot)
        self.emitter.env["i"] = slot

    def test_only_the_sign_is_known_even_when_the_start_is_zero(self):
        self.bind(1, integer("literal", 0))
        self.assertEqual(self.emitter.cast_range(self.index), (0, (1 << 63) - 1))
        self.assertLess(self.emitter.value_range(self.index)[0], 0)
        # A mutable local shadowing this name does not share the fact.
        self.bind(2, integer("literal", 0), index=False)
        self.assertLess(self.emitter.cast_range(self.index)[0], 0)

    def test_negative_and_dynamic_starts(self):
        for slot, start in enumerate((integer("literal", -1), integer("name", "start"))):
            self.bind(slot, start)
            self.assertLess(self.emitter.cast_range(self.index)[0], 0)
        self.bind(2, integer("literal", (1 << 63) - 1))
        self.assertEqual(self.emitter.cast_range(self.index), (0, (1 << 63) - 1))

    def test_wrap_drops_only_the_complete_low_word_mask(self):
        operand = integer("call", "next")
        mask = integer("literal", 0xffffffff)
        for pair in ([mask, operand], [operand, mask]):
            self.assertIs(self.emitter.low_word(Node("binary", None, "&", pair)), operand)
        for op, value in (("&", 255), ("&", 0xfffffffe), ("|", 0xffffffff)):
            expr = Node("binary", None, op, [operand, integer("literal", value)])
            self.assertIs(self.emitter.low_word(expr), expr)

    def test_lowered_inclusive_range_with_continue(self):
        with TemporaryDirectory() as folder:
            source = Path(folder, "range.crk")
            source.write_text("""fn words(end: i64) -> u32 {
    mut total: u32 = 0
    for i in 0..=end {
        if i == 1 { continue }
        let word = i as u64
        total = total ^ ((word & 4294967295) as u32)
    }
    return total
}
fn main() { print(words(4)) }
""")
            fn = checked(source).functions["words"]
        index, = (n for n in nodes_of(fn) if n.attrs.get("loop_index"))
        emitter = FunctionEmitter(None, fn)
        emitter.remember_range(index, 1)
        emitter.env[index.value] = 1
        casts = {n.attrs["resolved"].name: n.children[0] for n in nodes_of(fn) if n.kind == "cast"}
        self.assertEqual(emitter.cast_range(casts["u64"]), (0, (1 << 63) - 1))
        self.assertEqual(emitter.cast_range(casts["u32"]), (0, 0xffffffff))
        self.assertEqual(emitter.low_word(casts["u32"]).value, "word")
