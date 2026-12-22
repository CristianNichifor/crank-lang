"""Replayed slice coordinates and receiver roots across nested record writes."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import BorrowedDispatch, lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, nodes, structural, verification


SOURCE = """type Counter { value: i32 }
type Window { items: []Counter }
type Shelf { left: Window, right: Window }
type Box { shelf: Shelf }
trait Read { fn current(self: ref Self) -> ref i32 }
impl Read for Counter {
    fn current(self: ref Self) -> ref i32 { return ref self.value }
}
fn use_parts(left: mut []Counter, right: []Counter) {}
fn run(data: []Counter, other: []Counter, spare: mut []Counter, flag: bool) {
    let first = Window { items: data[2..4] }
    let second = Window { items: other[1..3] }
    let shelf = Shelf { left: first, right: second }
    let original = Box { shelf: shelf }
    mut box = original
    let saved = box.shelf
    box.shelf.left = second
    let selected = Read.current(box.shelf.left.items[0])
    print(selected)
    use_parts(mut spare[0..1], box.shelf.left.items)
    use_parts(mut spare[0..2], saved.left.items)
    if flag { box.shelf.left = first }
    let either = Read.current(box.shelf.left.items[0])
    print(either)
    use_parts(mut spare[0..2], box.shelf.left.items)
    box.shelf.right = first
    use_parts(mut spare[0..1], box.shelf.left.items)
    box.shelf = shelf
    use_parts(mut spare[0..2], box.shelf.left.items)
}
fn main() {}
"""


class NestedDescriptorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            cls.ir = lower(compile_path(path)[1], borrowed_dispatch=BorrowedDispatch("Read", ("Counter",)))

    def test_replay_preserves_valid_program(self):
        before = self.ir.dump()
        with verification("direct-wasm"):
            structural(self.ir, "replay")
            concrete_calls(self.ir, "replay")
        self.assertEqual(self.ir.dump(), before)

    def test_receiver_keeps_reaching_field_origins(self):
        for result, missing in (("selected", "other"), ("either", "data"), ("either", "other")):
            with self.subTest(result=result, missing=missing), verification("native"):
                ir = deepcopy(self.ir)
                fn = ir.functions["run"]
                binding = next(n.attrs["binding"] for n in nodes(fn.children) if n.kind == "bind" and n.value == result)
                params = {p.value: p.attrs["binding"] for p in fn.attrs["params"]}
                origins = ir.binding_info[binding]["origins"]
                if result == "selected":
                    # The overwritten field no longer contributes a receiver.
                    origins.remove(params["data"])
                    concrete_calls(ir, "replacement")
                origins.remove(params[missing])
                with self.assertRaisesRegex(IRInvariantError, "omits the receiver origin"):
                    concrete_calls(ir, "replacement")

    def test_overlap_follows_field_writes_copies_joins_and_parent_replacements(self):
        for index, owner in enumerate(("other", "data", "data", "other", "data")):
            with self.subTest(call=index, owner=owner), verification("direct-wasm"):
                ir = deepcopy(self.ir)
                fn = ir.functions["run"]
                calls = [n for n in nodes(fn.children) if n.kind == "call" and n.children[0].value == "use_parts"]
                left = calls[index].children[1].children[0]
                left.children[0] = deepcopy(next(n for n in nodes(fn.children) if n.kind == "name" and n.value == owner))
                structural(ir, "touching intervals")
                left.children[2].value += 1
                with self.assertRaisesRegex(IRInvariantError, "cannot rederive disjoint descriptor loans"):
                    structural(ir, "overlap")
