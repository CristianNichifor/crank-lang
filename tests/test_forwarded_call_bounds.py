"""One direct forwarding edge may preserve a bound on the same slice."""
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.ir import bounds_facts, call_bounds_audit
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


def probes(name):
    ir = checked(Path(__file__).parent / "fixtures" / (name + ".crk"))
    return ir, {call.children[0].value: (view.attrs["binding"], call)
                for step in ir.functions["probe"].children[:-1]
                for view, call in [step.children[0].children]}


class ForwardedCallBoundsTests(unittest.TestCase):
    def test_returned_local_and_branch_call_preserve_parameter_position(self):
        ir, calls = probes("forwarded-bounds")
        cache = {}
        for name, position in (("take", 0), ("choose", 1)):
            with self.subTest(name=name):
                view, call = calls[name]
                self.assertEqual(bounds_facts.callee_result_bounds(call, ir, cache), {position})
                self.assertTrue(bounds_facts.call_index_proven(
                    view, call, lambda node: bounds_facts.callee_result_bounds(node, ir, cache)))
                call_bounds_audit.index("probe", ir, view, call)

    def test_unsafe_returns_and_wrong_slice_fail_even_with_forged_cache(self):
        ir, calls = probes("forwarded-bounds-negative")
        for name in ("other_view", "reassigned", "mixed", "shifted", "recursive"):
            with self.subTest(name=name):
                view, call = calls[name]
                self.assertEqual(bounds_facts.callee_result_bounds(call, ir, {}),
                                 {1} if name == "other_view" else set())
                with patch.object(bounds_facts, "result_below_parameters", return_value={0}), \
                        self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
                    call_bounds_audit.index("probe", ir, view, call)

    def test_inner_callee_requires_a_direct_local_body(self):
        ir, calls = probes("forwarded-bounds")
        view, call = calls["take"]
        inner = ir.functions["take"].children[0].children[0]
        for table, key in ((ir.imported, "current"), (inner.attrs, "indirect")):
            with self.subTest(key=key), patch.dict(table, {key: True}):
                self.assertFalse(bounds_facts.callee_result_bounds(call, ir, {}))
                with self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
                    call_bounds_audit.index("probe", ir, view, call)

    def test_leaf_and_wrapper_caches_cannot_change_the_depth_limit(self):
        ir, calls = probes("forwarded-bounds-negative")
        for order in (("outer", "forward"), ("forward", "outer")):
            cache = {}
            for name in order:
                view, call = calls[name]
                self.assertEqual(bounds_facts.callee_result_bounds(call, ir, cache),
                                 {0} if name == "forward" else set())
        view, call = calls["outer"]
        with self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
            call_bounds_audit.index("probe", ir, view, call)
