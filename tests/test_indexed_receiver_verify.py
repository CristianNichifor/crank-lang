"""Replaying an indexed loan must distinguish an element address from a copy."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Ty
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import BorrowedDispatch, lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.origin_verify import OriginEvidence
from crank_lang.ir.pass_verify import concrete_calls, nodes, verification


SOURCE = """
type Counter { value: i32 }
type Window { items: []Counter }
trait Read { fn current(self: ref Self) -> ref i32 }
impl Read for Counter {
    fn current(self: ref Self) -> ref i32 { return ref self.value }
}
fn borrow(cursor: mut []Counter, next: mut []Counter, flag: bool, at: usize) {
    if flag { cursor = next }
    for mut cell in cursor {
        cell.value += 1
        let live = Read.current(cell)
        print(live)
    }
    for copy in cursor {
        let local = Read.current(copy)
        print(local)
    }
    let alias = mut cursor[at]
    alias.value += 1
    let indexed = Read.current(alias)
    print(indexed)
}
fn main() {}
"""


class IndexedReceiverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                raise AssertionError(diagnostics)
            cls.ir = lower(checker, borrowed_dispatch=BorrowedDispatch("Read", ("Counter",)))

    def test_write_keeps_iteration_storage_and_copies_have_their_own(self):
        for result, lender in (("live", "cursor"), ("live", "next"), ("local", "copy"),
                               ("indexed", "cursor"), ("indexed", "next")):
            with self.subTest(result=result, lender=lender), verification("direct-wasm"):
                ir = deepcopy(self.ir)
                concrete_calls(ir, "unchanged")
                fn = ir.functions["borrow"]
                ids = {n.value: n.attrs["binding"] for n in (*fn.attrs["params"], *nodes(fn.children))
                       if n.kind in ("param", "for", "bind")}
                ir.binding_info[ids[result]]["origins"].remove(ids[lender])
                with self.assertRaisesRegex(IRInvariantError, "omits the receiver origin"):
                    concrete_calls(ir, "after write")

    def test_forged_indexed_view_cannot_redirect_a_descriptor(self):
        with verification("native"):
            ir = deepcopy(self.ir)
            fn = ir.functions["borrow"]
            index = next(n for n in nodes(fn.children) if n.kind == "index")
            index.attrs["resolved"] = Ty("Window")
            index.children[0].attrs["resolved"] = Ty("slice", Ty("Window"))
            with self.assertRaisesRegex(IRInvariantError, "indexed element contains a stored view"):
                OriginEvidence(ir, "corrupt index")
