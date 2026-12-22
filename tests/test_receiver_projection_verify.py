"""Reconstruct backing storage from concrete helper bodies and exclusive aliases."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Node
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import BorrowedDispatch, lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, nodes, verification


SOURCE = """type Counter { value: i32 }
type Window { items: []Counter }
type Shelf { left: Window, right: Window }
type Box { shelf: Shelf }
trait Read { fn current(self: ref Self) -> ref i32 }
impl Read for Counter {
    fn current(self: ref Self) -> ref i32 { return ref self.value }
}
fn pack(x: []Counter, b: []Counter, swap: bool) -> Shelf {
    let a = Window { items: x[1..] }
    let right = Window { items: b }
    if swap { return Shelf { left: right, right: right } }
    return Shelf { left: a, right: right }
}
fn wrap(s: Shelf) -> Box { return Box { shelf: s } }
fn run(data: []Counter, other: []Counter, flag: bool) {
    let pair = pack(data, other, flag)
    let saved = wrap(pair)
    let selected = Read.current(saved.shelf.left.items[0])
    print(selected)
    let fixed = Read.current(saved.shelf.right.items[0])
    print(fixed)
}
fn via_alias(box: mut Box, other: []Counter, flag: bool) {
    let second = Window { items: other }
    if flag {
        let alias = mut box.shelf
        print(alias.left.items.len)
    }
    let selected = Read.current(box.shelf.left.items[0])
    print(selected)
}
fn main() {}
"""


class ReceiverProjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            cls.ir = lower(compile_path(path)[1], borrowed_dispatch=BorrowedDispatch("Read", ("Counter",)))

    def test_return_projection_replays_each_arm_without_sibling(self):
        for result, missing in (("selected", "data"), ("selected", "other"), ("fixed", "other")):
            with self.subTest(result=result, missing=missing), verification("native"):
                ir = deepcopy(self.ir)
                fn = ir.functions["run"]
                binding = next(n.attrs["binding"] for n in nodes(fn.children) if n.kind == "bind" and n.value == result)
                params = {p.value: p.attrs["binding"] for p in fn.attrs["params"]}
                origins = ir.binding_info[binding]["origins"]
                if result == "fixed":
                    origins.remove(params["data"])
                    concrete_calls(ir, "sibling")
                origins.remove(params[missing])
                with self.assertRaisesRegex(IRInvariantError, "omits the receiver origin"):
                    concrete_calls(ir, "projection")

    def test_corrupt_write_through_alias_changes_receiver(self):
        with verification("direct-wasm"):
            ir = deepcopy(self.ir)
            concrete_calls(ir, "valid alias")
            fn = ir.functions["via_alias"]
            left = next(n for n in nodes(fn.children) if n.kind == "member" and n.value == "left")
            # A write forbidden by source checking redirects the field after
            # the alias is bound. The original origin is still advertised.
            target = deepcopy(left)
            body = fn.children[1].attrs["body"]
            alias = next(n for n in nodes(body) if n.kind == "name" and n.value == "alias")
            target.children[0] = deepcopy(alias)
            write = Node("assign", left.token, children=[target, deepcopy(fn.children[0].children[0])])
            body.append(write)
            with self.assertRaisesRegex(IRInvariantError, "omits the receiver origin"):
                concrete_calls(ir, "redirect")
