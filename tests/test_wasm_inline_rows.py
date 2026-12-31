"""Expansion rows must agree with the canonical byte encoder and decoder."""
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls
from crank_lang.backends.shared.wasm_binary import (
    LINE_MARK, LOCATION_MARK_BIT, OP, call, const, local_get, local_set, uleb,
)


class InlineRows(unittest.TestCase):
    def check(self, leaf, caller, expected, debug=None):
        self.assertEqual(inline_calls({0: leaf, 1: caller}, {1}, debug=debug), ({0}, {0}))
        self.assertEqual(caller.code, expected)
        self.assertEqual(caller.decoded, decode(expected))

    def test_wide_slots_branches_and_float_zeros(self):
        blocks = (OP["block"] + b"\x40") * 128
        ends = OP["end"] * 128
        leaf = Function(("i32",), None, ("f64",),
                        local_get(1) + OP["drop"] + blocks + local_get(0)
                        + OP["local.tee"] + uleb(0) + OP["drop"] + OP["return"] + ends)
        caller = Function((), None, ["i32"] * 128, call(3) + call(0))
        expected = (call(3) + local_set(128) + const(0, "f64") + local_set(129)
                    + OP["block"] + b"\x40" + local_get(129) + OP["drop"] + blocks + local_get(128)
                    + OP["local.tee"] + uleb(128) + OP["drop"] + OP["br"] + uleb(128) + ends + OP["end"])
        self.check(leaf, caller, expected)

    def test_debug_carriers_and_marks_surround_only_the_body(self):
        debug = DirectWasmBackend.__new__(DirectWasmBackend)
        debug.inline_names = {0: "add"}
        debug.location_marks = []
        line = const(LINE_MARK | 1, "i64") + OP["drop"]
        start = const(LINE_MARK | LOCATION_MARK_BIT, "i64") + OP["drop"]
        stop = const(LINE_MARK | LOCATION_MARK_BIT | 1, "i64") + OP["drop"]
        args = local_get(128) + const(-500, "i32")
        body = local_get(0) + local_get(1) + OP["i32.add"]
        leaf = Function(("i32", "i32"), "i32", ("i32",), local_get(2) + OP["drop"] + body)
        caller = Function((), "i32", ["i32"] * 129, line + args + call(0))
        expected = (line + const(0, "i32") + local_set(131) + start + local_get(131)
                    + OP["drop"] + args + OP["i32.add"] + stop)
        self.check(leaf, caller, expected, debug)
        self.assertEqual(debug.location_marks, [
            ("add", "inline_start", ((1, 0), (128, (-500,), 131), (129, 130, 131))),
            ("add", "inline_end", None),
        ])
