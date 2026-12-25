"""Shared operand-free steps must leave every evaluation plan value-identical."""
from dataclasses import FrozenInstanceError, fields
from types import SimpleNamespace
import unittest

from crank_lang.frontend.frontend import Ty, BOOL, VOID
from crank_lang.backends.shared import backend_sequence as sequence
from crank_lang.backends.shared.backend_sequence import (
    Gate, Parameter, Step, StepKind as K, plan_assignment, plan_call,
    plan_condition, plan_constructor, plan_eager, plan_move, plan_return,
    plan_short_circuit,
)

I32 = Ty("i32")
BUFFER = Ty("buffer", I32)
SLICE = Ty("slice", I32)
ERROR = Ty("error", I32)


def rows(steps):
    """Every field of every step, nested bodies included, without Step.__eq__."""
    return [tuple(rows(s.body) if f.name == "body" else getattr(s, f.name) for f in fields(Step))
            for s in steps]


def shape(steps):
    return [(s.kind, s.index) for s in steps]


class SharedStepTests(unittest.TestCase):
    def test_call_plan_keeps_operand_order_and_delays_handoffs(self):
        params = (Parameter(I32), Parameter(BUFFER), Parameter(SLICE),
                  Parameter(I32, mutable=True), Parameter(SLICE, mutable=True),
                  Parameter(BUFFER, readonly=True), Parameter(BUFFER))
        sources = (I32, BUFFER, Ty("array", I32, 4), I32, SLICE, BUFFER, BUFFER)
        plan = plan_call(iter(sources), iter(params), {})
        self.assertEqual(shape(plan), [
            (K.EVALUATE, 0), (K.ADAPT, 0),
            (K.EVALUATE, 1), (K.ADAPT, 1), (K.STAGE_OWNER, 1), (K.CLEAR_SOURCE, 1),
            (K.BORROW, 2),
            (K.MUTABLE_PLACE, 3), (K.CAPTURE_ADDRESS, 3),
            (K.MUTABLE_PLACE, 4), (K.ADAPT, 4), (K.CAPTURE_VALUE, 4),
            (K.READONLY_BORROW, 5),
            (K.EVALUATE, 6), (K.ADAPT, 6), (K.STAGE_OWNER, 6), (K.CLEAR_SOURCE, 6),
            (K.HANDOFF_OWNER, 1), (K.HANDOFF_OWNER, 6), (K.INVOKE, None)])
        for step in plan[:-3]:
            self.assertEqual((step.source_type, step.target_type),
                             (sources[step.index], params[step.index].ty))
        for step in plan[-3:-1]:
            self.assertEqual((step.source_type, step.target_type), (BUFFER, BUFFER))
        self.assertEqual(rows(plan[-1:]), [(K.INVOKE, None, None, None, None, None, [])])
        self.assertIs(type(plan), tuple)

    def test_call_plan_error_order(self):
        both = Parameter(I32, mutable=True, readonly=True)
        with self.assertRaisesRegex(ValueError, "counts differ"):
            plan_call((I32,), (both, both), {})          # the count is checked first
        with self.assertRaisesRegex(ValueError, "mutable and readonly"):
            plan_call((I32, I32), (Parameter(I32), both), {})
        with self.assertRaisesRegex(ValueError, "Unsupported short-circuit operator: 'xor'"):
            plan_short_circuit("xor", BOOL, BOOL)
        with self.assertRaises(TypeError):
            plan_short_circuit([], BOOL, BOOL)
        self.assertEqual(plan_call((), (), {}), (Step(K.INVOKE),))

    def test_call_plan_asks_ownership_once_per_owned_candidate(self):
        asked = []
        saved = sequence.owns
        sequence.owns = lambda ty, records: asked.append(ty) or saved(ty, records)
        try:
            plan_call((I32, SLICE, BUFFER, I32), (Parameter(I32), Parameter(SLICE),
                      Parameter(BUFFER), Parameter(I32, mutable=True)), {})
        finally:
            sequence.owns = saved
        self.assertEqual(asked, [I32, BUFFER])

    def test_plans_with_shared_steps_match_their_spelled_out_form(self):
        self.assertEqual(rows(plan_condition(BOOL)), rows((
            Step(K.MARK_TEMPORARIES), Step(K.EVALUATE, 0, BOOL),
            Step(K.INITIALIZE_RESULT, 0, BOOL, BOOL), Step(K.RELEASE_TEMPORARIES))))
        tail = (Step(K.CLEANUP_ALL), Step(K.RETURN))
        self.assertEqual(rows(plan_return(None, VOID)), rows((Step(K.EMPTY_RETURN, target_type=VOID),) + tail))
        self.assertEqual(rows(plan_return(VOID, VOID)), rows((
            Step(K.EVALUATE, 0, VOID), Step(K.EMPTY_RETURN, target_type=VOID)) + tail))
        self.assertEqual(rows(plan_return(I32, ERROR)), rows((
            Step(K.EVALUATE, 0, I32), Step(K.ADAPT, 0, I32, ERROR),
            Step(K.CAPTURE_RETURN, 0, I32, ERROR), Step(K.CLEAR_SOURCE, 0, I32)) + tail))
        self.assertEqual(rows(plan_return(BUFFER, SLICE)), rows((
            Step(K.BORROW, 0, BUFFER, SLICE), Step(K.CAPTURE_RETURN, 0, SLICE, SLICE)) + tail))
        for operator, gate in (("and", Gate.TRUE), ("or", Gate.FALSE), ("catch", Gate.FAILED)):
            left = ERROR if operator == "catch" else BOOL
            result = I32 if operator == "catch" else BOOL
            body = (Step(K.ENTER_SCOPE), Step(K.EVALUATE, 1, result),
                    Step(K.SET_RESULT, 1, result, result), Step(K.CLEAR_SOURCE, 1, result),
                    Step(K.CLEANUP_BRANCH))
            expected = (Step(K.EVALUATE, 0, left),
                        Step(K.INITIALIZE_RESULT, 0, left, result, operator=operator),
                        Step(K.BRANCH, 0, left, result, gate=gate, body=body))
            if operator == "catch":
                expected += (Step(K.CLEAR_SOURCE, 0, left),)
            self.assertEqual(rows(plan_short_circuit(operator, left, result)), rows(expected))

    def test_shared_steps_cannot_change_between_plans(self):
        first = plan_return(I32, I32)
        with self.assertRaises(FrozenInstanceError):
            first[-1].index = 3
        with self.assertRaises(FrozenInstanceError):
            plan_call((), (), {})[-1].body = (first[0],)
        with self.assertRaises(FrozenInstanceError):
            plan_short_circuit("and", BOOL, BOOL)[2].body[0].gate = Gate.TRUE
        with self.assertRaises(FrozenInstanceError):
            plan_condition(BOOL)[0].index = 0
        # A consumer that mutates its own plan container leaves later plans whole.
        mine = list(plan_return(None, VOID)); mine.clear()
        self.assertEqual(shape(plan_return(None, VOID)),
                         [(K.EMPTY_RETURN, None), (K.CLEANUP_ALL, None), (K.RETURN, None)])
        self.assertEqual(rows(plan_return(I32, I32)), rows(first))

    def test_unshared_plans_are_unchanged(self):
        self.assertEqual(shape(plan_eager(iter((I32, BUFFER)))), [(K.EVALUATE, 0), (K.EVALUATE, 1)])
        self.assertEqual(shape(plan_constructor((I32, BUFFER), Ty("Pair"))),
                         [(K.EVALUATE, 0), (K.EVALUATE, 1), (K.CAPTURE_RESULT, None),
                          (K.CLEAR_SOURCE, 0), (K.CLEAR_SOURCE, 1)])
        self.assertEqual(shape(plan_assignment(I32, I32, "+=")),
                         [(K.MUTABLE_PLACE, 0), (K.CAPTURE_ADDRESS, 0), (K.SNAPSHOT, 0),
                          (K.EVALUATE, 1), (K.COMBINE, 1), (K.ADAPT, 1), (K.STORE, 1)])
        self.assertEqual(shape(plan_move(BUFFER, {})),
                         [(K.MUTABLE_PLACE, 0), (K.CAPTURE_VALUE, 0), (K.CLEAR_SOURCE, 0)])

    def test_verifier_accepts_the_plans(self):
        from crank_lang.ir import sequence_verify
        from crank_lang.ir.exit_verify import return_steps
        params = (Parameter(I32), Parameter(BUFFER), Parameter(SLICE, mutable=True))
        sequence_verify.call("f", None, params, {}, plan_call((I32, BUFFER, SLICE), params, {}))
        for operator in ("and", "or", "catch"):
            node = SimpleNamespace(value=operator, children=[None, None])
            sequence_verify.conditional("f", node, plan_short_circuit(operator, BOOL, BOOL))
        return_steps(plan_return(I32, I32), SimpleNamespace(value="f"), None)


if __name__ == "__main__":
    unittest.main()
