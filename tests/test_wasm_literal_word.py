"""Direct Wasm word reads with a fixed offset, using mock operand slots."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from crank_lang.backends.direct_wasm.direct_wasm import FunctionEmitter
from crank_lang.backends.shared.wasm_binary import OP, const, local_get, memory_op


class LiteralWordTests(unittest.TestCase):
    def read(self, ty, offset):
        data = SimpleNamespace(attrs={"resolved": "slice"})
        index = SimpleNamespace(kind="name" if offset is None else "literal", value=offset)
        args = [data, None, index]
        call = SimpleNamespace(kind="call", attrs={"resolved": SimpleNamespace(name=ty)})
        layout = SimpleNamespace(offset={"data": 0, "len": 8}.__getitem__)
        backend = SimpleNamespace(layouts=SimpleNamespace(layout=lambda *_: layout),
                                  ir=SimpleNamespace(call_parts=lambda _: ("load_little_endian", args)),
                                  trap=Mock(return_value=OP["unreachable"]))
        emitter = SimpleNamespace(backend=backend, view_fields=lambda _: None,
                                  eager_slots=Mock(return_value=(b"", (0, 1))))
        code = FunctionEmitter.expr(emitter, call)
        emitter.eager_slots.assert_called_once_with([data, index])
        self.assertEqual(backend.trap.call_args.args[:2], (call, "R004"))
        return code

    def test_literal_offset_uses_the_end_bound_and_unaligned_load(self):
        for ty, width, load, offset in (("u64", 8, "i64.load", 8), ("u32", 4, "i32.load", 16),
                                        ("i16", 2, "i32.load16_s", 257), ("u64", 8, "i64.load", 0xffffffff)):
            with self.subTest(ty=ty, offset=offset):
                guard = (local_get(0) + memory_op("i64.load", offset=8)
                         + const(offset + width, "i64") + OP["i64.lt_u"]
                         + OP["if"] + b"\x40" + OP["unreachable"] + OP["end"])
                self.assertEqual(self.read(ty, offset),
                                 guard + local_get(0) + memory_op("i32.load") + memory_op(load, offset=offset))

    def test_dynamic_or_larger_than_memory32_offset_keeps_full_width_checks(self):
        for offset in (None, 1 << 32, (1 << 64) - 1):
            code = self.read("u32", offset)
            self.assertIn(OP["i64.gt_u"] + OP["i32.or"] + OP["if"], code)
            self.assertTrue(code.endswith(local_get(1) + OP["i32.wrap_i64"] + OP["i32.add"] + memory_op("i32.load")))
