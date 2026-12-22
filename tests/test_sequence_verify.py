"""Perturb the actual emission recipes after source validation."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend as native
from crank_lang.backends.direct_wasm import direct_wasm as wasm, direct_wasm_memory as memory
from crank_lang.backends.shared.backend_sequence import Gate
from crank_lang.ir import pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


def program():
    with TemporaryDirectory() as folder:
        path = Path(folder, "probe.crk")
        path.write_text("""type Cell { n: i32 }
fn read(c: ref Cell, i: i32) -> bool { print(i) return c.n < i }
fn mark(i: i32) -> i32 { print(i) return i }
fn either(a: bool, b: bool) -> bool { return a or b }
fn main() {
    let c = Cell { n: 1 }
    print(either(read(c, mark(2)), read(c, mark(3))) and read(c, mark(4)))
    print(mark(1) < mark(2))
}
""")
        return checked(path)


class SequenceTests(unittest.TestCase):
    def test_artifacts_match(self):
        for backend in (native.CBackend, wasm.DirectWasmBackend):
            ordinary = backend(program()).generate()[0]
            with pass_verify.verification("sequence"):
                self.assertEqual(ordinary, backend(program()).generate()[0])

    def test_conditional_recipe(self):
        original = native.plan_short_circuit
        for defect in ("gate", "hoist", "cleanup"):
            def corrupt(*args):
                left, init, branch, *tail = original(*args)
                if defect == "gate":
                    branch = replace(branch, gate=Gate.FAILED)
                elif defect == "hoist":
                    return left, init, branch.body[1], branch
                else:
                    branch = replace(branch, body=branch.body[:-1])
                return left, init, branch, *tail

            with self.subTest(defect=defect), pass_verify.verification("native"), \
                    patch.object(native, "plan_short_circuit", corrupt), \
                    self.assertRaisesRegex(IRInvariantError, "conditional sequencing"):
                native.CBackend(program()).generate()

    def test_reordered_operands(self):
        for module, planner in ((native, "plan_call"), (memory, "plan_call"),
                                (native, "plan_eager"), (wasm, "plan_eager")):
            original = getattr(module, planner)
            backend = native.CBackend if module is native else wasm.DirectWasmBackend

            def reversed_plan(*args):
                return original(*args)[::-1]

            with self.subTest(module=module.__name__, planner=planner), pass_verify.verification("sequence"), \
                    patch.object(module, planner, reversed_plan), \
                    self.assertRaisesRegex(IRInvariantError, "sequencing"):
                backend(program()).generate()

    def test_inverted_wasm_boolean(self):
        original = wasm.const

        def wrong_constant(value, ty):
            return original(0 if value == 1 and ty == "i32" else value, ty)

        with pass_verify.verification("direct-wasm"), patch.object(wasm, "const", wrong_constant), \
                self.assertRaisesRegex(IRInvariantError, "Wasm conditional sequencing"):
            wasm.DirectWasmBackend(program()).generate()
