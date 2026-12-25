"""Mutation tests for the consumption obligations retained by lowering."""
from copy import deepcopy
from pathlib import Path
import unittest

from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.ownership_verify import verify_moves
from crank_lang.ir.pass_verify import nodes, verification
from tools.checks.conformance import checked


class MustConsumeReplay(unittest.TestCase):
    def test_removed_transfer_survives_last_use_cleanup(self):
        with verification("native"):
            ir = checked(Path("tests/pass/must-consume.crk"))
            self.assertIn("File", ir.must_consume)
            self.assertNotIn("File", ir.must_close)
            verify_moves(ir, "reused")
            fn = ir.functions["use"]
            fn.children = [node for node in fn.children if not any(
                n.kind == "call" and ir.call_parts(n)[0] == "close" for n in nodes([node]))]
            with self.assertRaisesRegex(IRInvariantError, "function use: MustConsume"):
                verify_moves(ir, "reused")

    def test_removed_close_before_loop_exit(self):
        with verification("direct-wasm"):
            ir = checked(Path("tests/pass/must-consume.crk"))
            for edge in ("break", "continue"):
                with self.subTest(edge=edge):
                    broken = deepcopy(ir)
                    loop = next(n for n in broken.functions["main"].children if n.kind == "while")
                    call = next(stmt for stmt in loop.attrs["body"] if any(
                        n.kind == "call" and ir.call_parts(n)[0] == "close" for n in nodes([stmt])))
                    call.kind, call.children, call.value = edge, [], None
                    with self.assertRaisesRegex(IRInvariantError, "function main: MustConsume"):
                        verify_moves(broken, "reused")

    def test_a_deferred_call_takes_an_owner_once(self):
        with verification("native"):
            ir = checked(Path("tests/pass/defer-owner.crk"))
            verify_moves(ir, "reused")
            outer, moved = deepcopy(ir), deepcopy(ir)
            body = outer.functions["exits"].children
            loop = next(node for node in body if node.kind == "for" or node.attrs.get("range_scope"))
            while loop.kind != "for" and loop.kind != "while":
                loop = next(node for node in loop.attrs["body"] if node.kind in {"for", "while"})
            taken = next(node for node in body if node.kind == "defer")
            body.remove(taken)
            loop.attrs["body"].insert(0, taken)
            with self.assertRaisesRegex(IRInvariantError, "function exits: .*in a loop"):
                verify_moves(outer, "reused")
            body = moved.functions["changed"].children
            taken = next(node for node in body if node.kind == "defer")
            body.insert(body.index(taken), deepcopy(taken))
            with self.assertRaisesRegex(IRInvariantError, "function changed: .*deferred use"):
                verify_moves(moved, "reused")

    def test_error_path_needs_deferred_handle_release(self):
        with verification("native"):
            ir = checked(Path("tests/fixtures/host-file-scope.crk"))
            self.assertIn("Session", ir.must_close)
            verify_moves(ir, "reused")
            fn = ir.functions["deferred"]
            fn.children = [node for node in fn.children if node.kind != "defer"]
            with self.assertRaisesRegex(IRInvariantError, "function deferred: MustConsume: typed-error"):
                verify_moves(ir, "reused")
