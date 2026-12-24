"""Cleanup state is the same on all paths that meet; a path that leaves meets none."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.backends.shared.backend_cleanup import CleanupScheduler
from crank_lang.ir.exit_verify import exit_actions
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.ownership_verify import verify_moves
from crank_lang.ir.pass_verify import nodes, verification
from tools.checks.conformance import checked


SOURCE = """import "base:cleanup"
type Item { value: i32 }
impl cleanup.Cleanup for Item { fn cleanup(self: mut Self) { print(self.value) } }
type Box { item: Item }
fn take(b: Box) -> bool { return b.item.value > 0 }
fn use_pair(a: ref Box, b: Box) -> bool { return a.item.value == b.item.value }
fn pair(a: Box, b: Box) -> bool { return use_pair(a, move b) }
fn early(b: Box, cond: bool) -> bool {
    if cond { return take(move b) } else { return take(move b) }
}
fn both(b: Box, cond: bool) {
    if cond { print(take(move b)) } else { print(take(move b)) }
}
fn leaves(b: Box, cond: bool) {
    while cond { if cond { print(take(move b)) return } }
}
fn plain(b: Buffer(u8), cond: bool) {
    while cond { if cond { let c = move b print(c.len) break } }
}
fn guard(b: Box, cond: bool) -> bool { return take(move b) and cond }
enum Part { One(Item), Two { a: Item, b: i32 } }
enum Slot { Empty, One(Item), Two(Item), Bytes(Buffer(u8)), Count(i32) }
fn left(s: Slot) { match move s { Slot.One(i) { print(i.value) } _ { print("rest") } } }
fn left_buffer(s: Slot) {
    match move s { Slot.One(i) { print(i.value) } Slot.Bytes(_) {} Slot.Two(i) { print(i.value) } Slot.Empty {} Slot.Count(_) {} }
}
fn left_fields(p: Part) { match move p { Part.One(i) { print(i.value) } Part.Two { a: _, b: _ } {} } }
fn none_left(s: Slot) {
    match move s { Slot.One(i) { print(i.value) } Slot.Two(i) { print(i.value) } Slot.Bytes(b) { print(b.len) } _ { print("rest") } }
}
fn left_early(s: Slot) { match move s { Slot.One(i) { print(i.value) } _ { return } } }
fn taken_early(s: Slot) { match move s { Slot.One(i) { print(i.value) return } _ { print("rest") } } }
fn main() {}
"""


class CleanupJoinReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(SOURCE)
            with verification("native"):
                cls.ir = checked(path)

    def without_else(self, name):
        ir = deepcopy(self.ir)
        branch = ir.functions[name].children[0]
        self.assertEqual(branch.kind, "if")
        branch.attrs["else"].clear()
        return ir

    def test_cleanup_moves_must_agree_where_paths_meet(self):
        with verification("native"), self.assertRaisesRegex(IRInvariantError, "Cleanup owner moved on only one path"):
            verify_moves(self.without_else("both"), "join")

    def test_an_early_exit_keeps_its_moves(self):
        with verification("native"):
            verify_moves(self.without_else("early"), "join")

    def test_a_loop_must_be_left_after_an_outer_move(self):
        for name in ("leaves", "plain"):
            for ending in ("dropped", "continue"):
                ir = deepcopy(self.ir)
                loop, = (n for n in ir.functions[name].children if n.kind == "while")
                last = loop.attrs["body"][-1].attrs["body"]
                if ending == "dropped": del last[-1]
                else: last[-1].kind, last[-1].children, last[-1].value = "continue", [], None
                with self.subTest(name=name, ending=ending), verification("native"), \
                        self.assertRaisesRegex(IRInvariantError, "before the next iteration|on only one path"):
                    verify_moves(ir, "loop")

    def test_a_cleanup_owner_may_not_reach_the_code_after_a_loop(self):
        ir = deepcopy(self.ir)
        loop, = (n for n in ir.functions["leaves"].children if n.kind == "while")
        last = loop.attrs["body"][-1].attrs["body"][-1]
        last.kind, last.children, last.value = "break", [], None
        with verification("native"), self.assertRaisesRegex(IRInvariantError, "moved before a break"):
            verify_moves(ir, "loop")

    def takes(self, ir, name):
        return [n for n in nodes(ir.functions[name].children) if n.kind == "enum_take"]

    def test_a_take_says_when_another_arm_leaves_an_owner(self):
        # Without the mark the emitters stop tracking the scrutinee, and the payload left there leaks.
        for name, marks in (("left", 1), ("left_buffer", 2), ("left_fields", 1), ("none_left", 0), ("left_early", 0), ("taken_early", 0)):
            ir = deepcopy(self.ir)
            marked = [take for take in self.takes(ir, name) if take.attrs.pop("payload_left", False)]
            with self.subTest(name=name), verification("native"):
                self.assertEqual(len(marked), marks)
                if marks:
                    with self.assertRaisesRegex(IRInvariantError, "leaves an owned payload that nothing destroys"):
                        verify_moves(ir, "match")
                else:
                    verify_moves(ir, "match")

    def test_short_circuit_cannot_skip_move(self):
        ir = deepcopy(self.ir)
        ir.functions["guard"].children[0].children[0].children.reverse()
        with verification("native"), self.assertRaisesRegex(IRInvariantError, "conditional operand"):
            verify_moves(ir, "join")

    def test_later_move_cannot_destroy_earlier_argument(self):
        ir = deepcopy(self.ir)
        call = ir.functions["pair"].children[0].children[0]
        call.children[2].children[0] = deepcopy(call.children[1])
        with verification("native"), self.assertRaisesRegex(IRInvariantError, "earlier argument"):
            verify_moves(ir, "call")

    def test_duplicate_registrations_fail_even_if_unwind_matches(self):
        fn = self.ir.functions["early"]
        for edge in ("return", "typed-error propagation"):
            for action in ("owner", "defer"):
                with self.subTest(edge=edge, action=action), verification("native"):
                    scheduler = CleanupScheduler()
                    outer, inner = scheduler.push(), scheduler.push()
                    if action == "owner":
                        owner = outer.add_owner("b", fn.attrs["params"][0].attrs["type"])
                        inner.owners.append(owner)
                    else:
                        inner.defers.append(outer.defer(fn.children[0], {}, {}))
                    with self.assertRaisesRegex(IRInvariantError, "duplicate registration"):
                        list(exit_actions(scheduler, 0, edge != "return", fn, None, edge))
