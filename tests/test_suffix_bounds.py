"""Checked distances back from a stable slice length retain the exact slack."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.ir import bounds_audit, bounds_facts, call_bounds_audit
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.semantics.place_addresses import stable_view_bindings
from tools.checks.conformance import checked


SOURCE = """fn tail(s: []u8, other: []u8, distance: usize) -> usize {
    let last = s.len - 4
    return last + 3
}

fn probe(s: []u8, other: []u8, distance: usize) -> u8 {
    return s[tail(s, other, distance)]
}

export extern "C" fn entry(i: usize) -> u8 {
    return probe("abcd", "abcdef", i)
}
"""


def program(body):
    with TemporaryDirectory() as root:
        path = Path(root, "suffix.crk")
        path.write_text(SOURCE.replace("let last = s.len - 4\n    return last + 3", body))
        return checked(path)


def caller(ir):
    view, call = ir.functions["probe"].children[0].children[0].children
    return view.attrs["binding"], call


class SuffixBoundsTests(unittest.TestCase):
    def test_exact_offset_for_initializers_and_assignments(self):
        for prefix in ("let last = ", "mut last = distance\n    last = "):
            with self.subTest(prefix=prefix):
                ir = program(prefix + "s.len - 4\n    return last + 3")
                fn = ir.functions["tail"]
                views = stable_view_bindings(fn, set())
                step, returned = fn.children[-2:]
                index = returned.children[0]
                view = fn.attrs["params"][0].attrs["binding"]
                key = index.children[0].attrs["binding"]
                fact = bounds_facts.length_fact(step, views)
                self.assertEqual(fact, (view, key, 3))
                bounds_audit.assigned("tail", step, set(), views, (fact,))
                proof = bounds_facts.view_index_proven({fact}, view, index)
                self.assertEqual(proof, (index.children[0], 3))
                bounds_audit.element("tail", index, view, {fact}, proof)
                self.assertIsNone(bounds_facts.length_fact(step, set()))
                self.assertFalse(bounds_facts.result_below_parameters(fn, {key}))
                outer, call = caller(ir)
                self.assertEqual(bounds_facts.callee_result_bounds(call, ir, {}), {0})
                call_bounds_audit.index("probe", ir, outer, call)

    def test_wrong_slice_one_past_dynamic_distance_and_overwrite_keep_checks(self):
        for body in ("let last = other.len - 4 return last",
                     "let last = s.len - 4 return last + 4",
                     "let last = s.len - 0 return last",
                     "let last = s.len - distance return last",
                     "mut last = s.len - 4 last = distance return last",
                     "mut last = s.len - 4 if distance > 0 { last = s.len } return last"):
            with self.subTest(body=body):
                ir = program(body)
                view, call = caller(ir)
                self.assertNotIn(0, bounds_facts.callee_result_bounds(call, ir, {}))
                with self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
                    call_bounds_audit.index("probe", ir, view, call)

    def test_under_typed_subtraction_has_no_proof(self):
        ir = program("let last = s.len - 4 return last + 3")
        fn = ir.functions["tail"]
        views = stable_view_bindings(fn, set())
        step = fn.children[0]
        value = step.children[0]
        fact = bounds_facts.length_fact(step, views)
        for node in (value, *value.children):
            with self.subTest(kind=node.kind), patch.dict(node.attrs, {"resolved": None}):
                self.assertIsNone(bounds_facts.length_fact(step, views))
                with self.assertRaisesRegex(IRInvariantError, "bounds assignment validation"):
                    bounds_audit.assigned("tail", step, set(), views, (fact,))

    def test_audit_replays_subtraction_before_accepting_inflated_slack(self):
        ir = program("let last = s.len - 4 return last + 4")
        fn = ir.functions["tail"]
        view = fn.attrs["params"][0].attrs["binding"]
        key = fn.children[0].attrs["binding"]
        index = fn.children[1].children[0]
        self.assertIsNone(bounds_facts.view_index_proven({(view, key, 3)}, view, index))
        forged = (view, key, 4)
        outer, call = caller(ir)
        with patch.object(bounds_facts, "length_fact", return_value=forged), \
                self.assertRaisesRegex(IRInvariantError, "bounds assignment validation"):
            call_bounds_audit.index("probe", ir, outer, call)
