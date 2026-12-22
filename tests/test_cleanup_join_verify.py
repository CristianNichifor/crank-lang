"""Cleanup state is path-independent even when a branch exits early."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.backends.shared.backend_cleanup import CleanupScheduler
from crank_lang.ir.exit_verify import exit_actions
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.ownership_verify import verify_moves
from crank_lang.ir.pass_verify import verification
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
fn guard(b: Box, cond: bool) -> bool { return take(move b) and cond }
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

    def test_cleanup_moves_must_agree_even_on_early_exit(self):
        for name in ("early", "both"):
            with self.subTest(name=name), verification("native"):
                ir = deepcopy(self.ir)
                branch = ir.functions[name].children[0]
                branch.attrs["else"].clear()
                with self.assertRaisesRegex(IRInvariantError, "Cleanup owner moved on only one path"):
                    verify_moves(ir, "join")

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
