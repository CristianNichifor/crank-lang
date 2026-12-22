"""Reject forged call-count proofs before native or Wasm emission."""
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend as native
from crank_lang.backends.direct_wasm import direct_wasm as wasm
from crank_lang.ir import pass_verify
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from test_call_count_sums import SOURCE, checked


def program(source=SOURCE):
    checker, diagnostics = checked(source)
    assert not diagnostics
    return lower(checker)


BACKENDS = ((native.CBackend, "native"), (wasm.DirectWasmBackend, "direct-wasm"))


class CallCountProofTests(unittest.TestCase):
    def test_verification_preserves_valid_code(self):
        for backend, target in BACKENDS:
            with self.subTest(target=target):
                regular = backend(program()).generate()
                with pass_verify.verification(target):
                    self.assertEqual(backend(program()).generate(), regular)

    def test_one_invalid_return_disqualifies_every_sum(self):
        for name in ("seeded", "weighted", "twice", "scaled", "other", "narrow"):
            self.reject(name, SOURCE)

    def test_recursive_argument_is_outside_the_sum(self):
        source = """fn count(depth: i64) -> i64 {
    if depth == 0 { return 1 }
    return 1 + count(depth + -1)
}
fn main() { print(count(3)) }
"""
        self.reject("count", source, nested=True)

    def reject(self, name, source, nested=False):
        for backend, target in BACKENDS:
            with self.subTest(function=name, target=target):
                ir = program(source)

                def forge(fn):
                    if fn.value != name:
                        return frozenset()
                    sums = [node for node in pass_verify.nodes(fn.children)
                            if node.kind == "binary" and node.value == "+"]
                    return frozenset({id(sums[-1] if nested else sums[0])})

                producer = (patch.object(native, "call_count_additions", lambda fn, *_: forge(fn))
                            if target == "native" else
                            patch.object(wasm, "module_call_count_additions", lambda fns, _: forge(fns[name])))
                with producer, pass_verify.verification(target), self.assertRaises(IRInvariantError) as fault:
                    backend(ir).generate()
                diagnostic = fault.exception.diagnostic
                self.assertIn(f"call-count addition [{target}], function {name}", diagnostic.message)
                self.assertGreater(diagnostic.token.line, 0)
