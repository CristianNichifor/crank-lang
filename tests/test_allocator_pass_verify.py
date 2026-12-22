"""Fresh provider rewrites and cached slab proofs preserve storage identity."""
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import allocator_lowering
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, verification
from tools.checks.conformance import checked

SOURCE = """import "base:mem"
error Error { include mem.Error, include mem.SlabError }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut left = try slab_reserve(i32, mut heap, 2)
    mut right = try slab_reserve(i32, mut heap, 2)
    let a = try slab_push(mut left, 7)
    let b = try slab_push(mut right, 9)
    print(left[a], right[b])
}
"""


class AllocatorPassTests(unittest.TestCase):
    def checked(self):
        _, _, checker, diagnostics = compile_source(SOURCE)
        self.assertEqual(diagnostics, [])
        return checker

    def test_provider_rewrite_rejects_misdirection_and_operand_reordering(self):
        original = allocator_lowering.lower_allocators

        def corrupt(ir, allocating):
            original(ir, allocating)
            call = next(n for n in nodes(ir.functions["main"].children)
                        if n.kind == "call" and n.children[0].value == "slab_reserve")
            if change == "operation":
                call.attrs["callee"] = call.children[0].value = "buffer.reserve"
            else:
                call.children[1:] = reversed(call.children[1:])

        for change in ("operation", "operand order"):
            with self.subTest(change=change), verification("native"), patch.object(
                    allocator_lowering, "lower_allocators", corrupt):
                with self.assertRaises(IRInvariantError) as caught:
                    lower(self.checked())
                message = caught.exception.diagnostic.message
                self.assertIn("allocator lowering [native], function main", message)
                self.assertIn(change, message)

    def test_cached_allocations_cannot_lose_provider_evidence(self):
        ir = checked(Path(__file__).parent / "pass" / "allocator-authority.crk")
        call = next(n for fn in ir.functions.values() for n in nodes(fn.children)
                    if n.kind == "call" and n.children[0].value == "allocator_reserve")
        with verification("native"):
            CBackend(ir)
            del call.children[1].attrs["allocator_provider_type"]
            with self.assertRaises(IRInvariantError) as caught:
                CBackend(ir)
            self.assertIn("provider authority", caught.exception.diagnostic.message)

    @staticmethod
    def swap_ids(ir, *_):
        left, right = [n for n in nodes(ir.functions["main"].children)
                       if n.attrs.get("proof") == "slab-brand"]
        # The two IDs have identical types and valid declarations, but
        # only one is a valid proof for the left-hand allocation.
        left.children[1], right.children[1] = right.children[1], left.children[1]

    def test_late_rewrite_must_preserve_brand_proof(self):
        with verification("native"), self.assertRaises(IRInvariantError) as caught:
            lower(self.checked(), _observe=self.swap_ids)
        self.assertIn("slab-brand proof [native], function main", caught.exception.diagnostic.message)

    def test_reused_slab_index_must_still_belong_to_same_owner(self):
        ir = lower(self.checked())
        before = ir.dump()
        targets = (("native", CBackend), ("wasm", CBackend), ("direct-wasm", DirectWasmBackend))
        for target, backend in targets:
            with self.subTest(target=target), verification(target):
                backend(ir)
                self.assertEqual(before, ir.dump())
        self.swap_ids(ir)
        for target, backend in targets:
            with self.subTest(target=target), verification(target):
                with self.assertRaises(IRInvariantError) as caught:
                    backend(ir)
                self.assertIn(f"slab-brand proof [{target}], function main", caught.exception.diagnostic.message)
