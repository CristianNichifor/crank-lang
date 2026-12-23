"""The ownership and origin replays do less work per node and still decide alone.

The ownership replay now searches the earlier operands of a call only when a
transfer asks, remembers which parameters of a callee take ownership, and
answers a shared type object before hashing it. The origin replay walks a body
into one list and skips operands that have nothing to replay. Each case pins
the verdict, text and node that depend on one of those paths, or restates the
unshared computation and compares it with the shared one.
"""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Ty, expression_children
from crank_lang.ir import origin_verify
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.origin_verify import DescriptorDefinitions, OriginEvidence
from crank_lang.ir.ownership_verify import verify_moves
from crank_lang.ir.pass_verify import nodes, verification
from tools.checks.conformance import checked

OWNERS = """import "base:cleanup"
type Item { value: i32 }
impl cleanup.Cleanup for Item { fn cleanup(self: mut Self) { print(self.value) } }
type Box { item: Item }
fn take(b: Box) -> bool { return b.item.value > 0 }
fn peek(b: ref Box) -> bool { return b.item.value > 0 }
fn both(a: Box, b: Box) -> bool { return a.item.value == b.item.value }
fn use_pair(a: ref Box, b: Box) -> bool { return a.item.value == b.item.value }
fn mixed(a: ref Box, flag: bool) -> bool { return flag and a.item.value > 0 }
fn pair(a: Box, b: Box) -> bool { return use_pair(a, move b) }
fn nested(a: Box, b: Box) -> bool { return mixed(a, take(move b)) }
fn twice(a: Box, b: Box) -> bool { return both(move a, move b) }
fn after(a: Box) -> bool {
    let seen = peek(a)
    let taken = take(move a)
    return seen and taken
}
fn first(a: Box) -> bool { return take(move a) }
fn second(b: Box) -> bool { return take(move b) }
fn main() {}
"""

VIEWS = """import "base:mem"

type Writer { data: mut []u8 }

fn count(data: []u8) -> usize { return data.len }
fn fill(data: mut []u8, value: u8) { for i in 0..data.len { data[i] = value } }
fn redirect(first: mut []u8, second: mut []u8, other: bool) -> Writer {
    if other { first = second }
    return Writer { data: first }
}
fn tail(data: []u8, skip: usize) -> []u8 {
    if skip > data.len or count(data) == 0 { return data }
    return data[skip..data.len]
}
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    mut bytes = try buffer(u8, mut heap, 4)
    mut table = [4]u8 { 1, 2, 3, 4 }
    fill(mut table, 7)
    fill(mut bytes, 9)
    let part = tail(table, 1)
    let whole: []u8 = view(bytes)
    print(count(part) + count(whole))
    return
}
"""


def lowered(source):
    with TemporaryDirectory() as work:
        path = Path(work) / "main.crk"
        path.write_text(source)
        with verification("native"):
            return checked(path)


def rejection(ir):
    with verification("native"):
        try:
            verify_moves(ir, "replay")
        except IRInvariantError as error:
            return error.diagnostic.message, error.node
    return None


class OwnershipReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = lowered(OWNERS)

    def test_a_valid_program_is_accepted_and_left_unchanged(self):
        before = self.ir.dump()
        self.assertIsNone(rejection(self.ir))
        self.assertEqual(self.ir.dump(), before)

    def test_a_move_cannot_end_an_earlier_operand_of_its_call(self):
        ir = deepcopy(self.ir)
        call = ir.functions["pair"].children[0].children[0]
        call.children[2].children[0] = deepcopy(call.children[1])
        self.assertEqual(rejection(ir), (
            "Compiler IR invariant: replay [native], function pair: move invalidates an earlier argument using 'a'",
            call.children[2].children[0]))

    def test_an_inner_call_keeps_the_operands_of_the_outer_one(self):
        ir = deepcopy(self.ir)
        call = ir.functions["nested"].children[0].children[0]
        inner = call.children[2]
        inner.children[1].children[0] = deepcopy(call.children[1])
        self.assertEqual(rejection(ir), (
            "Compiler IR invariant: replay [native], function nested: move invalidates an earlier argument using 'a'",
            inner.children[1].children[0]))

    def test_protection_ends_with_the_call(self):
        # `after` reads its owner in one call and moves it in the next statement.
        ir = deepcopy(self.ir)
        ir.functions = {name: ir.functions[name] for name in ("take", "peek", "after")}
        self.assertIsNone(rejection(ir))

    def test_a_use_after_a_move_is_reported_before_the_operand_search(self):
        ir = deepcopy(self.ir)
        call = ir.functions["twice"].children[0].children[0]
        call.children[2].children[0] = deepcopy(call.children[1].children[0])
        self.assertEqual(rejection(ir), (
            "Compiler IR invariant: replay [native], function twice: affine binding 'a' used after a move or cleanup",
            call.children[2].children[0]))

    def test_every_call_of_a_callee_is_checked_against_its_parameters(self):
        # `first` is replayed before `second`: the remembered modes of `take` still apply.
        ir = deepcopy(self.ir)
        call = ir.functions["second"].children[0].children[0]
        call.children[1] = call.children[1].children[0]
        self.assertEqual(rejection(ir), (
            "Compiler IR invariant: replay [native], function second: "
            "transfer of affine binding 'b' requires an explicit move", call.children[1]))
        # A borrowing parameter of another callee takes nothing.
        self.assertTrue(self.ir.functions["peek"].attrs["params"][0].attrs.get("readonly"))
        ir = deepcopy(self.ir)
        ir.functions = {name: ir.functions[name] for name in ("take", "peek", "after")}
        self.assertIsNone(rejection(ir))

    def test_an_equal_type_in_another_object_gets_the_same_answer(self):
        ir = deepcopy(self.ir)

        def fresh(ty):
            return ty if not isinstance(ty, Ty) else Ty(ty.name, fresh(ty.elem), ty.size, tuple(map(fresh, ty.args)))

        for fn in ir.functions.values():
            for param in fn.attrs["params"]:
                param.attrs["type"] = fresh(param.attrs["type"])
            for node in nodes(fn.children):
                if "resolved" in node.attrs:
                    node.attrs["resolved"] = fresh(node.attrs["resolved"])
        for info in ir.binding_info.values():
            info["type"] = fresh(info["type"])
        self.assertIsNone(rejection(ir))
        call = ir.functions["second"].children[0].children[0]
        call.children[1] = call.children[1].children[0]
        self.assertEqual(rejection(ir)[0], "Compiler IR invariant: replay [native], function second: "
                                           "transfer of affine binding 'b' requires an explicit move")


class Unshared(OriginEvidence):
    """The operand walk as it was: every node entered, every kind compared again."""

    seen = None

    def writable_place(self, place):
        type(self).seen.append(id(place))
        super().writable_place(place)

    def expression(self, node, pending):
        if node.kind == "prefix" and node.value == "mut":
            self.writable_place(node.children[0])
        if node.kind == "binary" and node.value in {"and", "or", "catch"}:
            left, right = node.children
            self.expression(left, pending)
            self.expression(right, pending.copy())
            return
        for child in expression_children(node):
            self.expression(child, pending)
        if node.kind == "prefix" and node.value == "move" and node.children[0].kind == "name":
            identity = node.children[0].attrs.get("binding")
            if identity in self.handles:
                pending.pop(identity, None)
            elif any(identity in roots for roots in pending.values()):
                raise AssertionError("the fixtures hold no outstanding loan")


class Shared(OriginEvidence):
    seen = None

    def writable_place(self, place):
        type(self).seen.append(id(place))
        super().writable_place(place)


class OriginReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.programs = [lowered(VIEWS), lowered(OWNERS)]

    def test_a_body_is_listed_in_the_order_of_the_shared_walk(self):
        total = 0
        for ir in self.programs:
            for fn in ir.functions.values():
                for body in (fn.children, tuple(fn.children), []):
                    listed = origin_verify._walk(body)
                    self.assertEqual([id(node) for node in listed], [id(node) for node in nodes(body)])
                    total += len(listed)
        self.assertGreater(total, 200)

    def test_the_operand_walk_checks_the_same_places_and_keeps_the_same_evidence(self):
        tables = ("backing", "view_origins", "local_storage", "loans_after", "before", "after", "returned", "view_types")
        for ir in self.programs:
            Unshared.seen, Shared.seen = [], []
            with verification("native"):
                old = Unshared(ir, "origins", verify_drops=True)
                new = Shared(ir, "origins", verify_drops=True)
            self.assertEqual(Shared.seen, Unshared.seen)
            for table in tables:
                self.assertEqual(getattr(new, table), getattr(old, table), table)
        self.assertTrue(Unshared.seen or Shared.seen is not None)

    def test_a_stored_view_behind_a_writable_index_is_still_rejected(self):
        ir = deepcopy(self.programs[0])
        call = next(node for node in nodes(ir.functions["main"].children)
                    if node.kind == "call" and ir.call_parts(node)[0] == "fill")
        place = call.children[1].children[0]
        forged = deepcopy(place)
        index = type(place)("index", place.token, None, [forged, deepcopy(call.children[2])],
                            {"resolved": Ty("slice", Ty("u8"))})
        call.children[1].children[0] = index
        with verification("native"):
            with self.assertRaises(IRInvariantError) as raised:
                OriginEvidence(ir, "origins")
        self.assertEqual(raised.exception.diagnostic.message, "Compiler IR invariant: origins [native], function main: "
                                                              "writable indexed element contains a stored view")
        self.assertIs(raised.exception.node, index)

    def test_descriptor_definitions_are_unchanged_by_the_listed_walk(self):
        ir = self.programs[0]
        fn = ir.functions["redirect"]
        found = DescriptorDefinitions(fn, ir)
        first = fn.attrs["params"][0].attrs["binding"]
        self.assertEqual(found.max_fields, len(ir.records))
        self.assertEqual(found.aliases, {})
        self.assertEqual(found.iterators, {})
        # One assignment redirects `first`; its right side is the recorded definition.
        assign = next(node for node in nodes(fn.children) if node.kind == "assign")
        self.assertEqual([(id(node), skip) for node, skip in found.values.values()], [(id(assign.children[1]), 0)])
        returned = next(node for node in nodes(fn.children) if node.kind == "return")
        name = next(node for node in nodes(returned.children)
                    if node.kind == "name" and node.attrs.get("binding") == first)
        # Either the entry value, named by its own key, or that assignment reaches the return.
        self.assertEqual(found.before[id(name)][(first, ())], frozenset({(first, ()), 0}))
        self.assertEqual([source if source is None else id(source) for source in found.reaching(name)],
                         [None, id(assign.children[1])])


if __name__ == "__main__":
    unittest.main()
