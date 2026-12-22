"""Inject incorrect loop proof decisions at both code generation boundaries."""
from unittest import TestCase
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, verification
from test_loop_accumulators import BOUND_BYTE, GUARDED, SOURCE, lowered


EMITTERS = ((backend, backend.CBackend, "bounded_accumulator_operations"),
            (direct_wasm, direct_wasm.DirectWasmBackend, "module_bounded_accumulator_operations"))


class AccumulatorAuditTests(TestCase):
    def test_artifacts_match_with_counter_and_predicate_replay(self):
        for text in (SOURCE, GUARDED, BOUND_BYTE):
            for module, emitter, _ in EMITTERS:
                with self.subTest(emitter=emitter.__name__, size=len(text)):
                    before = emitter(lowered(text)).generate()
                    with verification(module.__name__):
                        self.assertEqual(before, emitter(lowered(text)).generate())

    def test_forged_decisions_rejected(self):
        for target in ("nineteen", "skipping", "rewritten", "seeded"):
            for module, emitter, producer in EMITTERS:
                with self.subTest(target=target, emitter=emitter.__name__):
                    ir = lowered()
                    fn = ir.functions[target]
                    multiply = next(n for n in nodes(fn.children) if n.kind == "binary" and n.value == "*")
                    def forge(subject, *_):
                        return {id(multiply)} if subject is fn or isinstance(subject, dict) else set()
                    with patch.object(module, producer, forge), verification(module.__name__):
                        with self.assertRaisesRegex(IRInvariantError, "accumulator verification.*" + target):
                            emitter(ir).generate()
