"""Structural checks for padded record arguments without compiling a module."""
from types import SimpleNamespace
import unittest

from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter, add_offset
from crank_lang.backends.shared.wasm_binary import OP, const, local_get, memory_op
from crank_lang.frontend.frontend import Node, Ty


class RecordSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.em = object.__new__(MemoryEmitter)
        self.em.expr = lambda code: code
        self.slot = add_offset(local_get(1), 16)

    def snapshot(self, size, fields):
        offsets = {"f_" + name: offset for name, offset, _, _ in fields}
        layout = SimpleNamespace(size=size, offset=offsets.__getitem__)
        sizes = {"bool": 1, "i32": 4, "u32": 4, "u64": 8, "f64": 8, "slice": 16}
        self.em.layout = lambda ty: layout if ty.name == "Row" else SimpleNamespace(size=sizes[ty.name])
        values = {name: code for name, _, _, code in fields}
        types = [Ty(kind) for _, _, kind, _ in fields]
        return self.em.record_snapshot(self.slot, Ty("Row"), values, types)

    def test_variant_tag_can_cover_padding_but_never_the_payload(self):
        enum = Ty("Choice")
        self.em.owns = lambda ty: False
        for kind, width in (("u32", 4), ("u64", 8)):
            with self.subTest(kind=kind):
                payload = Ty(kind)
                field = Node("variant", None, attrs={"type": payload})
                record = Node("enum", None, "Choice", [field])
                self.em.backend = SimpleNamespace(ir=SimpleNamespace(records={"Choice": record}))
                layout = SimpleNamespace(size=2 * width, offset=lambda key, *rest: 0 if key == "tag" else width)
                self.em.layout = lambda ty: layout if ty == enum else SimpleNamespace(size=4 if ty.name == "u32" else 8)
                value = Node("literal", None, 7, attrs={"resolved": payload})
                literal = Node("variant", None, children=[value], attrs={"resolved": enum, "tag": 1})
                word = "i32" if width == 4 else "i64"
                self.em.expr = lambda node: const(node.value, word)
                store = memory_op(word + ".store")
                expected = self.slot + const(1, word) + store + add_offset(self.slot, width) + const(7, word) + store
                self.assertEqual(self.em.build_into(self.slot, literal, enum), expected)

    def test_padded_service_default_needs_only_four_word_stores(self):
        zero = const(0, "i64")
        code = self.snapshot(32, [("count", 0, "u64", zero), ("errors", 8, "u64", zero),
                                  ("total", 16, "u64", zero), ("longest", 24, "u32", const(0, "i32"))])
        stores = b"".join(local_get(1) + zero + memory_op("i64.store", offset=i) for i in (16, 24, 32, 40))
        self.assertEqual(code, stores + self.slot)

    def test_nonconstant_operands_run_in_source_order_before_any_write(self):
        first = OP["call"] + b"\x03"
        second = local_get(2) + local_get(3) + b"\x80"  # i64.div_u
        code = self.snapshot(24, [("flag", 16, "u32", first), ("count", 0, "u64", second),
                                  ("zero", 8, "u64", const(0, "i64"))])
        operands = add_offset(self.slot, 16) + first + self.slot + second
        operands += add_offset(self.slot, 8) + const(0, "i64")
        fill = self.slot + const(0, "i32") + const(24, "i32") + OP["memory.fill"] + b"\x00"
        self.assertEqual(code, operands + fill + memory_op("i64.store") * 2 + memory_op("i32.store") + self.slot)

    def test_nested_mark_keeps_single_expandable_fill_for_three_padding_bytes(self):
        for flag, number in ((local_get(3), local_get(4)), (const(0, "i32"), const(9, "i32"))):
            code = self.snapshot(8, [("a", 4, "bool", flag), ("z", 0, "i32", number)])
            operands = add_offset(self.slot, 4) + flag + self.slot + number
            fill = self.slot + const(0, "i32") + const(8, "i32") + OP["memory.fill"] + b"\x00"
            self.assertEqual(code, operands + fill + memory_op("i32.store") + memory_op("i32.store8") + self.slot)

    def test_negative_zero_and_zero_address_are_values_to_store(self):
        negative = const(-0.0, "f64")
        code = self.snapshot(32, [("source", 0, "slice", const(0, "i32")), ("number", 16, "f64", negative),
                                  ("count", 24, "u32", const(0, "i32"))])
        self.assertIn(negative, code)
        self.assertIn(OP["memory.copy"], code)
        self.assertIn(memory_op("f64.store"), code)

    def test_large_padding_keeps_fill_and_tiled_records_skip_it(self):
        fields = [("count", 0, "u64", const(0, "i64"))]
        large = [(f"n{i}", i * 8, "u64", const(0, "i64")) for i in range(4)]
        large.append(("flag", 32, "u32", const(0, "i32")))
        self.assertIn(OP["memory.fill"], self.snapshot(40, large))
        self.assertEqual(self.snapshot(8, fields), self.slot + const(0, "i64") + memory_op("i64.store") + self.slot)
