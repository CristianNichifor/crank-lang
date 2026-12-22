"""Mutation checks for arithmetic omissions in native C and Direct Wasm."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend as native
from crank_lang.backends.direct_wasm import direct_wasm as wasm
from crank_lang.ir import pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


BACKENDS = ((native, native.CBackend, "native"), (wasm, wasm.DirectWasmBackend, "direct-wasm"))


def program(body):
    with TemporaryDirectory() as directory:
        path = Path(directory, "probe.crk")
        path.write_text('export extern "C" fn probe(x: i32, y: i32) -> i32 {\n' + body + '\n}\n')
        return checked(path)


def emit(backend, ir, no_trap=True):
    emitter = backend(ir)
    emitter.no_trap = no_trap
    return emitter.generate()[0]


class ArithmeticAuditTests(unittest.TestCase):
    def test_bad_no_trap_operator(self):
        for expression in ("x + y", "x * y", "x - y", "x >> (y & 32)", "(x & 255) << 24",
                           "x / y", "x % (y | 1)", "int.floor_div(x, y)", "int.floor_rem(x, y)"):
            ir = program("return " + expression)
            proof = "proven_floor_divisor" if "floor" in expression else "proven_no_trap_operator"
            for module, backend, target in BACKENDS:
                with self.subTest(target=target, expression=expression), pass_verify.verification(target):
                    original = getattr(module, proof)

                    def forged(node, *args):
                        if proof == "proven_floor_divisor" or node.value not in ("&", "|"):
                            return True
                        return original(node, *args)

                    with patch.object(module, proof, forged), self.assertRaises(IRInvariantError) as raised:
                        emit(backend, ir)
                    diagnostic = raised.exception.diagnostic
                    self.assertIn("integer arithmetic validation", diagnostic.message)
                    self.assertIn("function probe", diagnostic.message)
                    self.assertIn(target, diagnostic.message)
                    self.assertEqual(diagnostic.token.line, 2)

    def test_exact_requires_a_dominating_guard(self):
        for body in ("if x < 100 { return 0 } return x + 1", "let z = y & 65535 return z * z"):
            with self.subTest(body=body), pass_verify.verification("direct-wasm"):
                with patch.object(wasm.FunctionEmitter, "exact", return_value=True):
                    with self.assertRaisesRegex(IRInvariantError, "integer arithmetic validation"):
                        emit(wasm.DirectWasmBackend, program(body), False)

    def test_valid_proofs_leave_artifacts_unchanged(self):
        for body, no_trap in (
            ("return ((x & 15) - 7) * (y & 31)", True),
            ("return (x & 255) << (y & 7)", True),
            ("return x / ((y & 31) | 1)", True),
            ("return int.floor_rem(x, -1)", True),
            ("if x > 100 or x < -100 { return 0 } let z = x + 1 return z * z", False),
            ("if x < 100 { return x + 1 } return 0", False),
        ):
            ir = program(body)
            for _, backend, target in BACKENDS:
                with self.subTest(target=target, body=body):
                    plain = emit(backend, ir, no_trap)
                    with pass_verify.verification(target):
                        self.assertEqual(emit(backend, ir, no_trap), plain)
