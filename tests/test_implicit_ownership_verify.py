"""Forged concrete transfers fail before backend emission."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Node
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.ownership_verify import verify_moves
from crank_lang.ir.pass_verify import nodes, verification


SOURCE = """import "base:mem"

error Error { include mem.Error }

type Box { item: Buffer(u8) }
enum Optional { Absent, Present(Buffer(u8)) }

fn consume(data: Buffer(u8)) { assert(data.len == 1) }
fn length(data: ref Buffer(u8)) -> usize { return data.len }

fn calls(data: Buffer(u8)) { consume(move data) }
fn returns(data: Buffer(u8)) -> Buffer(u8) { return move data }
fn in_record(data: Buffer(u8)) -> Box { return Box { item: move data } }
fn in_array(data: Buffer(u8)) -> [1]Buffer(u8) { return [1]Buffer(u8) { move data } }
fn in_variant(data: Buffer(u8)) -> Optional { return Optional.Present(move data) }
fn borrowed(data: Buffer(u8)) -> usize { return length(ref data) }
fn pushed(dst: mut Buffer(Buffer(u8)), data: Buffer(u8)) -> Error!void {
    try buffer.push(mut dst, move data)
}
"""


class ImplicitOwnershipVerificationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        source = Path(temp.name) / "main.crk"
        source.write_text(SOURCE)
        _, checker, diagnostics, _ = compile_path(source)
        self.assertEqual(diagnostics, [])
        self.ir = lower(checker)

    def test_valid_transfers_are_read_only(self):
        before = self.ir.dump()
        with verification("native"):
            verify_moves(self.ir, "ownership")
        self.assertEqual(self.ir.dump(), before)

    def test_by_value_call_requires_a_move_on_backend_entry(self):
        call = self.ir.functions["calls"].children[0].children[0]
        call.children[1] = call.children[1].children[0]
        with verification("direct-wasm"):
            with self.assertRaisesRegex(IRInvariantError, r"Direct Wasm input ownership replay.*function calls.*explicit move"):
                DirectWasmBackend(self.ir)

    def test_consuming_intrinsic_cannot_copy_its_payload(self):
        call = next(node for node in nodes(self.ir.functions["pushed"].children)
                    if node.kind == "call" and self.ir.call_parts(node)[0] == "buffer.push")
        call.children[2] = call.children[2].children[0]
        with verification("native"):
            with self.assertRaisesRegex(IRInvariantError, r"function pushed.*explicit move"):
                verify_moves(self.ir, "ownership")

    def test_return_and_construction_cannot_copy_an_owner(self):
        for name, kind in (("returns", "return"), ("in_record", "record"), ("in_array", "array"), ("in_variant", "variant")):
            with self.subTest(kind=kind):
                ir = deepcopy(self.ir)
                returned = ir.functions[name].children[0]
                value = returned if kind == "return" else returned.children[0]
                if kind == "record":
                    fields = value.attrs["fields"]
                    fields["item"] = fields["item"].children[0]
                else:
                    value.children[0] = value.children[0].children[0]
                with verification("native"):
                    with self.assertRaisesRegex(IRInvariantError, rf"function {name}.*explicit move") as caught:
                        verify_moves(ir, "ownership")
                self.assertEqual(caught.exception.diagnostic.code, "I001")
                self.assertEqual(caught.exception.diagnostic.token.line, value.token.line)

    def test_shared_call_cannot_consume_its_argument(self):
        call = self.ir.functions["borrowed"].children[0].children[0]
        argument = call.children[1].children[0].children[0]
        call.children[1] = Node("prefix", argument.token, "move", [argument], {"resolved": argument.attrs["resolved"]})
        with verification("native"):
            with self.assertRaisesRegex(IRInvariantError, r"function borrowed.*no consuming destination"):
                verify_moves(self.ir, "ownership")
