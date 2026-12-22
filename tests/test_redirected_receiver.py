"""A selected receiver borrows the storage reachable through either branch."""
from copy import deepcopy
from pathlib import Path
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import BorrowedDispatch, lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, verification


def program():
    source = Path(__file__).parent / "fixtures" / "redirected-receiver.crk"
    return lower(compile_path(source)[1], borrowed_dispatch=BorrowedDispatch("Read", ("Counter",)))


class RedirectedReceiverTests(unittest.TestCase):
    def test_redirected_field_replays_on_both_emitters(self):
        for target, backend in (("native", CBackend), ("direct-wasm", DirectWasmBackend)):
            with self.subTest(target=target):
                expected = backend(program()).generate()
                previously_lowered = program()
                with verification(target):
                    self.assertEqual(backend(program()).generate(), expected)
                    self.assertEqual(backend(previously_lowered).generate(), expected)

    def test_nonempty_receiver_origins_must_cover_both_arms(self):
        original = program()
        for target, backend in (("native", CBackend), ("direct-wasm", DirectWasmBackend)):
            for name in ("cursor", "next"):
                with self.subTest(target=target, missing=name), verification(target):
                    ir = deepcopy(original)
                    fn = ir.functions["read"]
                    missing = next(p.attrs["binding"] for p in fn.attrs["params"] if p.value == name)
                    result = next(n for n in nodes(fn.children) if n.kind == "bind" and n.value == "selected")
                    roots = ir.binding_info[result.attrs["binding"]]["origins"]
                    roots.remove(missing)
                    self.assertTrue(roots)
                    with self.assertRaises(IRInvariantError) as error:
                        backend(ir).generate()
                    diagnostic = error.exception.diagnostic
                    self.assertEqual(diagnostic.code, "I001")
                    self.assertIn("function read", diagnostic.message)
                    self.assertIn(target, diagnostic.message)
                    self.assertEqual(diagnostic.token.line, result.token.line)
