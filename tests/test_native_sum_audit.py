"""Mutation checks for integer plans and entry guards in the shared C emitter."""
from dataclasses import replace
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import verification
from tools.checks.conformance import checked
from test_arithmetic_audit import program


FIXTURE = Path("tests/fixtures/length-and-sum-facts.crk")
C = backend.CBackend


class NativeSumAuditTests(TestCase):
    def test_operator_replays_the_guard_at_its_use(self):
        plan = backend.plan_arithmetic

        def unchecked(op, name):
            return replace(plan(op, name), checks=())

        with patch.object(backend, "plan_arithmetic", unchecked):
            for target in ("native", "clang-wasm"):
                for body, valid in (
                    ("if x > 100 or x < -100 { return 0 } let z = x + 1 return z * z", True),
                    ("if x < 100 { return x + 1 } return 0", True),
                    ("if x < 100 { return 0 } return x + 1", False),
                    ("let z = y & 65535 return z * z", False),
                    ("return x - y", False),
                    ("return x / y", False),
                    ("return -x", False),
                    ("mut t = x t += y return t", False),
                ):
                    with self.subTest(target=target, body=body):
                        ir = program(body)
                        plain = C(ir).generate()[0]
                        with verification(target):
                            if valid:
                                self.assertEqual(C(ir).generate()[0], plain)
                            else:
                                with self.assertRaisesRegex(IRInvariantError, "integer arithmetic validation"):
                                    C(ir).generate()

    def test_guard_replay_preserves_both_reduction_paths(self):
        ir = checked(FIXTURE)
        plain = C(ir).generate()[0]
        with verification("native"):
            self.assertEqual(C(ir).generate()[0], plain)

    def test_entry_test_must_cover_each_update(self):
        original = C.bounded_accumulators

        def forged(emitter, loop, value):
            result = original(emitter, loop, value)
            if result:
                key = next(iter(result))
                limit, step, sites = result[key]
                result[key] = corrupt(limit, step, sites)
            return result

        for corrupt in (
                lambda limit, step, sites: (limit, step - 1, sites),
                lambda limit, step, sites: (limit, step, sites + sites),
                lambda limit, step, sites: (limit - 1, step, sites)):
            with self.subTest(corrupt=corrupt), verification("clang-wasm"), patch.object(C, "bounded_accumulators", forged):
                with self.assertRaisesRegex(IRInvariantError, "slice sum validation"):
                    C(checked(FIXTURE)).generate()

    def test_magnitude_reduction_requires_the_original_target(self):
        original = C.magnitude_sum

        def forged(emitter, loop, value):
            result = original(emitter, loop, value)
            return ("other", result[1]) if result else None

        with verification("native"), patch.object(C, "magnitude_sum", forged):
            with self.assertRaisesRegex(IRInvariantError, "slice sum validation"):
                C(checked(FIXTURE)).generate()

    def test_range_sum_guard_must_cover_each_update(self):
        source = Path("tests/pass/range-sums.crk")
        plain = C(checked(source)).generate()[0]
        with verification("native"):
            self.assertEqual(C(checked(source)).generate()[0], plain)
        original = backend.range_sums

        def forged(loop):
            result = original(loop)
            return {name: corrupt(*decision) for name, decision in result.items()}

        for corrupt in (
                lambda limit, step, sites: (limit, step - 1, sites),
                lambda limit, step, sites: (limit, step, sites + sites),
                lambda limit, step, sites: (limit, step, sites[1:]),
                lambda limit, step, sites: (limit >> 1, step, sites)):
            with self.subTest(corrupt=corrupt), verification("native"), patch.object(backend, "range_sums", forged):
                with self.assertRaisesRegex(IRInvariantError, "slice sum validation"):
                    C(checked(source)).generate()
