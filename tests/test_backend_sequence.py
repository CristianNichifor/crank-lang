"""Exercise recipe ordering with effects and aborts, without a target emitter."""
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
import unittest

from crank_lang.frontend.frontend import Ty, BOOL, VOID
from crank_lang.backends.shared.backend_sequence import (
    Gate, Parameter, StepKind as K, plan_assignment, plan_call,
    plan_constructor, plan_eager, plan_return, plan_short_circuit,
    plan_condition, plan_move,
)


I32 = Ty("i32")
BUFFER = Ty("buffer", I32)
SLICE = Ty("slice", I32)


class TryExit(Exception):
    pass


class SequenceTests(unittest.TestCase):
    def test_condition_captures_before_releasing_only_new_temporaries(self):
        plan = plan_condition(BOOL)
        self.assertEqual([s.kind for s in plan],
                         [K.MARK_TEMPORARIES, K.EVALUATE,
                          K.INITIALIZE_RESULT, K.RELEASE_TEMPORARIES])
        for truth in (False, True):
            # Repeat a loop test: each evaluation must start with no leaked
            # condition owners, even on the final false iteration.
            owners = ["existing-local", "existing-temporary"]
            for _ in range(3):
                for step in plan:
                    if step.kind == K.MARK_TEMPORARIES:
                        mark = len(owners)
                    elif step.kind == K.EVALUATE:
                        self.assertEqual(step.index, 0)
                        owners.append("condition-owner")
                        value = {"truth": truth}
                    elif step.kind == K.INITIALIZE_RESULT:
                        self.assertEqual(step.target_type, BOOL)
                        captured = value["truth"]
                    elif step.kind == K.RELEASE_TEMPORARIES:
                        del owners[mark:]
                        value.clear()
                    else:
                        self.fail(step)
                self.assertEqual(captured, truth)
                self.assertEqual(owners, ["existing-local", "existing-temporary"])

    def test_condition_try_exit_skips_capture_and_local_release(self):
        events = []
        with self.assertRaises(TryExit):
            for step in plan_condition(BOOL):
                events.append(step.kind)
                if step.kind == K.EVALUATE:
                    # The expression's propagation path owns full cleanup.
                    raise TryExit
        self.assertEqual(events, [K.MARK_TEMPORARIES, K.EVALUATE])
        with self.assertRaises(ValueError):
            plan_condition(I32)

    def test_move_captures_value_before_clearing_original_owner(self):
        resource = object()
        place = {"value": resource}
        values, originals, tracked = {}, {}, []
        plan = plan_move(BUFFER, {})
        self.assertEqual([s.kind for s in plan],
                         [K.MUTABLE_PLACE, K.CAPTURE_VALUE, K.CLEAR_SOURCE])
        for step in plan:
            i = step.index
            if step.kind == K.MUTABLE_PLACE:
                originals[i] = values[i] = place
            elif step.kind == K.CAPTURE_VALUE:
                values[i] = values[i]["value"]
                tracked.append(values[i])
            elif step.kind == K.CLEAR_SOURCE:
                originals[i]["value"] = None
            else:
                self.fail(step)
        self.assertIs(values[0], resource)
        self.assertIsNone(place["value"])
        self.assertEqual(tracked, [resource])

    def test_move_clears_nested_owners_but_not_plain_values(self):
        record = Ty("Owner")
        records = {"Owner": SimpleNamespace(attrs={}, children=[
            SimpleNamespace(attrs={"type": BUFFER})])}
        for ty in (BUFFER, Ty("error", BUFFER), Ty("array", BUFFER, 2), record):
            plan = plan_move(ty, records)
            self.assertEqual(plan[-1].kind, K.CLEAR_SOURCE)
            self.assertEqual(plan[-1].source_type, ty)
        for ty in (I32, BOOL, SLICE, Ty("array", I32, 2)):
            self.assertEqual([s.kind for s in plan_move(ty, records)],
                             [K.MUTABLE_PLACE, K.CAPTURE_VALUE])

    def test_eager_operands_are_evaluated_once_in_source_order(self):
        effects = []
        operands = [lambda i=i: effects.append(i) for i in range(4)]
        for step in plan_eager([I32] * 4):
            self.assertEqual(step.kind, K.EVALUATE)
            operands[step.index]()
        self.assertEqual(effects, [0, 1, 2, 3])
        self.assertEqual(plan_eager([]), ())

    def test_constructor_captures_before_clearing_inputs(self):
        for types in ((), (BUFFER,), (BUFFER, BUFFER)):
            plan = plan_constructor(types, Ty("array", BUFFER, len(types)))
            source = {i: object() for i in range(len(types))}
            original = tuple(source.values())
            values = {}
            captured = None
            for step in plan:
                if step.kind == K.EVALUATE:
                    values[step.index] = source[step.index]
                elif step.kind == K.CAPTURE_RESULT:
                    captured = tuple(values.values())
                elif step.kind == K.CLEAR_SOURCE:
                    self.assertIsNotNone(captured)
                    source[step.index] = None
                else:
                    self.fail(step)
            self.assertEqual(captured, original)
            self.assertTrue(all(value is None for value in source.values()))

    def test_typed_call_selects_argument_preparation(self):
        array = Ty("array", I32, 3)
        sources = (I32, array, I32, array, BUFFER)
        params = (Parameter(I32), Parameter(SLICE), Parameter(I32, True),
                  Parameter(SLICE, True), Parameter(Ty("error", BUFFER)))
        plan = plan_call(sources, params, {})
        by_arg = {i: [step.kind for step in plan if step.index == i]
                  for i in range(len(sources))}
        self.assertEqual(by_arg[0], [K.EVALUATE, K.ADAPT])
        self.assertEqual(by_arg[1], [K.BORROW])
        self.assertEqual(by_arg[2], [K.MUTABLE_PLACE, K.CAPTURE_ADDRESS])
        self.assertEqual(by_arg[3], [K.MUTABLE_PLACE, K.ADAPT, K.CAPTURE_VALUE])
        self.assertEqual(by_arg[4], [K.EVALUATE, K.ADAPT, K.STAGE_OWNER,
                                     K.CLEAR_SOURCE, K.HANDOFF_OWNER])
        adaptation = next(s for s in plan if s.index == 4 and s.kind == K.ADAPT)
        self.assertEqual(adaptation.source_type, BUFFER)
        self.assertEqual(adaptation.target_type, Ty("error", BUFFER))
        self.assertEqual(plan[-1].kind, K.INVOKE)

    def execute_owner_call(self, abort_at=None):
        plan = plan_call((BUFFER, BUFFER, I32),
                         (Parameter(BUFFER), Parameter(BUFFER), Parameter(I32)), {})
        events, pending, handed, freed = [], {}, {}, []
        source, prepared = {}, {}
        try:
            for step in plan:
                i = step.index
                if step.kind == K.EVALUATE:
                    events.append(("evaluate", i))
                    if i == abort_at:
                        raise TryExit
                    source[i] = f"owner-{i}" if i < 2 else 7
                elif step.kind == K.ADAPT:
                    prepared[i] = source[i]
                elif step.kind == K.STAGE_OWNER:
                    pending[i] = prepared[i]
                elif step.kind == K.CLEAR_SOURCE:
                    source[i] = None
                elif step.kind == K.HANDOFF_OWNER:
                    handed[i] = pending.pop(i)
                    events.append(("handoff", i))
                elif step.kind == K.INVOKE:
                    events.append(("invoke", None))
                else:
                    self.fail(step)
        except TryExit:
            freed.extend(pending.values())
            pending.clear()
            events.append(("cleanup", None))
        return events, handed, freed

    def test_later_try_exit_prevents_all_handoffs_and_cleans_pending_owners(self):
        for abort_at in (1, 2):
            events, handed, freed = self.execute_owner_call(abort_at)
            self.assertEqual(handed, {})
            self.assertEqual(freed, [f"owner-{i}" for i in range(abort_at)])
            self.assertNotIn(("invoke", None), events)
            self.assertEqual(events[-1], ("cleanup", None))

    def test_successful_call_hands_off_only_after_last_evaluation(self):
        events, handed, freed = self.execute_owner_call()
        self.assertEqual(events, [("evaluate", 0), ("evaluate", 1),
                                  ("evaluate", 2), ("handoff", 0),
                                  ("handoff", 1), ("invoke", None)])
        self.assertEqual(handed, {0: "owner-0", 1: "owner-1"})
        self.assertEqual(freed, [])

    def test_record_ownership_and_mutable_owners(self):
        record = Ty("Owner")
        records = {"Owner": SimpleNamespace(attrs={}, children=[
            SimpleNamespace(attrs={"type": BUFFER})])}
        plan = plan_call((record, record),
                         (Parameter(record), Parameter(record, True)), records)
        self.assertEqual([s.index for s in plan if s.kind == K.HANDOFF_OWNER], [0])
        self.assertEqual([s.kind for s in plan if s.index == 1],
                         [K.MUTABLE_PLACE, K.CAPTURE_ADDRESS])

    def test_assignment_freezes_destination_and_value_before_rhs_effects(self):
        cells = [3, 10]
        destination = 0
        for step in plan_assignment(I32, I32, "+="):
            if step.kind == K.MUTABLE_PLACE:
                place = destination
            elif step.kind == K.CAPTURE_ADDRESS:
                pointer = place
            elif step.kind == K.SNAPSHOT:
                before = cells[pointer]
            elif step.kind == K.EVALUATE:
                cells[0] = 100
                destination = 1
                value = 1
            elif step.kind == K.COMBINE:
                self.assertEqual(step.operator, "+")
                value = before + value
            elif step.kind == K.ADAPT:
                pass
            elif step.kind == K.STORE:
                cells[pointer] = value
            else:
                self.fail(step)
        self.assertEqual(cells, [4, 10])
        simple = plan_assignment(I32, I32)
        self.assertNotIn(K.SNAPSHOT, [s.kind for s in simple])
        self.assertNotIn(K.COMBINE, [s.kind for s in simple])

    def test_return_captures_before_cleanup_changes_source(self):
        source = 7
        for step in plan_return(I32, I32):
            if step.kind == K.EVALUATE:
                value = source
            elif step.kind == K.ADAPT:
                pass
            elif step.kind == K.CAPTURE_RETURN:
                captured = value
            elif step.kind == K.CLEAR_SOURCE:
                value = None
            elif step.kind == K.CLEANUP_ALL:
                source = 99
            elif step.kind == K.RETURN:
                self.assertEqual(captured, 7)
            else:
                self.fail(step)
        for ty in (VOID, Ty("error", VOID)):
            plan = plan_return(None, ty)
            self.assertEqual([s.kind for s in plan],
                             [K.EMPTY_RETURN, K.CLEANUP_ALL, K.RETURN])
            self.assertEqual(plan[0].target_type, ty)

    def test_returned_void_call_leaves_no_value(self):
        self.assertEqual([s.kind for s in plan_return(VOID, VOID)], [K.EVALUATE, K.EMPTY_RETURN, K.CLEANUP_ALL, K.RETURN])
        self.assertIn(K.CAPTURE_RETURN, [s.kind for s in plan_return(VOID, Ty("error", VOID))])

    def test_short_circuit_rhs_is_gated_and_scope_local(self):
        for op, gate in (("and", Gate.TRUE), ("or", Gate.FALSE),
                         ("catch", Gate.FAILED)):
            left = Ty("error", BOOL) if op == "catch" else BOOL
            plan = plan_short_circuit(op, left, BOOL)
            self.assertEqual([s.index for s in plan if s.kind == K.EVALUATE], [0])
            branch = next(s for s in plan if s.kind == K.BRANCH)
            self.assertEqual(branch.gate, gate)
            for state in (False, True):
                # state is lhs truth, or lhs failure flag for catch.
                taken = not state if gate == Gate.FALSE else state
                events = []
                for step in branch.body if taken else ():
                    events.append(step.kind)
                self.assertEqual(K.EVALUATE in events, taken)
                if taken:
                    self.assertEqual(events, [K.ENTER_SCOPE, K.EVALUATE,
                                             K.SET_RESULT, K.CLEAR_SOURCE,
                                             K.CLEANUP_BRANCH])
            if op == "catch":
                self.assertEqual(plan[-1].kind, K.CLEAR_SOURCE)
                self.assertEqual(plan[-1].index, 0)
        void_branch = plan_short_circuit("catch", Ty("error", VOID), VOID)[2]
        self.assertEqual(void_branch.body[2].target_type, VOID)

    def test_recipes_are_immutable_and_do_not_retain_input_collections(self):
        sources, params = [BUFFER], [Parameter(BUFFER)]
        plan = plan_call(sources, params, {})
        sources.clear()
        params.clear()
        self.assertEqual(plan[0].source_type, BUFFER)
        self.assertIsInstance(hash(plan), int)
        with self.assertRaises(FrozenInstanceError):
            plan[0].index = 9
        branch = plan_short_circuit("and", BOOL, BOOL)[2]
        with self.assertRaises(FrozenInstanceError):
            branch.body[1].index = 0

    def test_empty_call_and_invalid_requests(self):
        self.assertEqual([s.kind for s in plan_call((), (), {})], [K.INVOKE])
        with self.assertRaises(ValueError):
            plan_call((I32,), (), {})
        with self.assertRaises(ValueError):
            plan_assignment(I32, I32, "?")
        with self.assertRaises(ValueError):
            plan_short_circuit("+", I32, I32)


if __name__ == "__main__":
    unittest.main()
