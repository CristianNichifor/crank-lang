"""Structural checks for padded record arguments without compiling a module."""
from types import SimpleNamespace
import unittest

from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter, add_offset
from crank_lang.backends.shared.wasm_binary import OP, const, local_get, memory_op
from crank_lang.frontend.frontend import Ty


class RecordSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.em = object.__new__(MemoryEmitter)
        self.em.expr = lambda code: code
        self.slot = add_offset(local_get(1), 16)

    def snapshot(self, size, fields):
        offsets = {"f_" + name: offset for name, offset, _, _ in fields}
        layout = SimpleNamespace(size=size, offset=offsets.__getitem__)
        sizes = {"u32": 4, "u64": 8, "f64": 8, "slice": 16}
        self.em.layout = lambda ty: layout if ty.name == "Row" else SimpleNamespace(size=sizes[ty.name])
        values = {name: code for name, _, _, code in fields}
        types = [Ty(kind) for _, _, kind, _ in fields]
        return self.em.record_snapshot(self.slot, Ty("Row"), values, types)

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
        gaps = (local_get(1) + const(0, "i64") + memory_op("i64.store", offset=24)
                + local_get(1) + const(0, "i32") + memory_op("i32.store", offset=36))
        self.assertEqual(code, operands + gaps + memory_op("i64.store") + memory_op("i32.store") + self.slot)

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
