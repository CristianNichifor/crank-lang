"""A guarded early return and a local end offset prove `s[at..end]`."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.ir import bounds_audit, bounds_facts, pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.semantics.place_addresses import stable_view_bindings
from tools.checks.conformance import checked


SOURCE = """fn window(s: []u8, at: usize) -> usize {
    BODY
}

export extern "C" fn entry(i: usize) -> usize {
    return window("abcdefgh", i)
}
"""

GUARDED = """if at + 4 > s.len { return 0 }
    let end = at + 4
    let part = s[at..end]
    return part.len"""


def function(body):
    with TemporaryDirectory() as root:
        path = Path(root, "window.crk")
        path.write_text(SOURCE.replace("BODY", body))
        return checked(path).functions["window"]


def parameters(fn):
    view, index = fn.attrs["params"][:2]
    return view.attrs["binding"], index.attrs["binding"]


def range_access(statement):
    return next(node for node in pass_verify.nodes((statement,))
                if len(node.children) == 3 and node.children[0].kind == "name")


def may_write(node, key):
    return bounds_facts.may_write_index(node, key, set())


class EndOffsetBoundsTests(unittest.TestCase):
    def test_guard_and_end_offset_prove_the_range(self):
        fn = function(GUARDED)
        view, at = parameters(fn)
        views = stable_view_bindings(fn, set())
        guard, step, part = fn.children[:3]
        end = step.attrs["binding"]
        kept = bounds_facts.facts_after_statement(guard, frozenset(), views, {}, may_write)
        self.assertIn((view, at, 3), kept)
        copied = bounds_facts.copy_facts(step, kept)
        self.assertEqual(copied, {(view, end, -1), (("atmost", end), at, 0)})
        self.assertFalse(bounds_facts.copy_facts(step, kept, {end}))
        self.assertNotIn((("atmost", end), at, 0), bounds_facts.copy_facts(step, kept, {at}))
        bounds_audit.assigned("window", step, kept, views, copied)
        facts = kept | copied
        access = range_access(part)
        self.assertTrue(bounds_facts.range_proven(facts, view, *access.children[1:]))
        bounds_audit.slice_range("window", access, views, facts)

    def test_range_needs_both_the_order_and_the_end_bound(self):
        fn = function(GUARDED)
        view, at = parameters(fn)
        views = stable_view_bindings(fn, set())
        step, part = fn.children[1:3]
        end = step.attrs["binding"]
        access = range_access(part)
        order, bound = (("atmost", end), at, 0), (view, end, -1)
        for name, facts in (("no order", {(view, at, 3), bound}),
                            ("reversed order", {(view, at, 3), bound, (("atmost", at), end, 0)}),
                            ("no end bound", {(view, at, 3), order}),
                            ("end one past", {(view, at, 3), order, (view, end, -2)})):
            with self.subTest(name=name):
                self.assertFalse(bounds_facts.range_proven(facts, view, *access.children[1:]))
                with self.assertRaisesRegex(IRInvariantError, "bounds range validation"):
                    bounds_audit.slice_range("window", access, views, facts)

    def test_order_needs_a_copied_length_bound(self):
        fn = function(GUARDED)
        view, at = parameters(fn)
        step = fn.children[1]
        end = step.attrs["binding"]
        for name, prior in (("limit only", {(("limit", 9), at, 0)}),
                            ("other index", {(view, end, 3)}),
                            ("too little room", {(view, at, 2)}),
                            ("length fact only", {(("atleast", 4), view, 0)})):
            with self.subTest(name=name):
                copied = bounds_facts.copy_facts(step, prior)
                self.assertNotIn((("atmost", end), at, 0), copied)
                self.assertFalse(any(fact[1] == at for fact in copied))

    def test_subtraction_and_assignment_do_not_order_source_below_target(self):
        for name, body, at_step in (
                ("subtraction", GUARDED.replace("let end = at + 4", "let end = at - 1"), 1),
                ("assignment", "mut end = at\n    " + GUARDED.replace("let end = at + 4", "end = at + 4"), 2)):
            with self.subTest(name=name):
                fn = function(body)
                view, at = parameters(fn)
                views = stable_view_bindings(fn, set())
                step = fn.children[at_step]
                end = step.attrs["binding"] if step.kind == "bind" else step.children[0].attrs["binding"]
                prior = {(view, at, 3)}
                forged = (("atmost", end), at, 0)
                self.assertNotIn(forged, bounds_facts.copy_facts(step, prior))
                with self.assertRaisesRegex(IRInvariantError, "bounds assignment validation"):
                    bounds_audit.assigned("window", step, prior, views, (forged,))

    def test_audit_rejects_forged_claims_for_the_end_offset(self):
        fn = function(GUARDED)
        view, at = parameters(fn)
        views = stable_view_bindings(fn, set())
        step = fn.children[1]
        end = step.attrs["binding"]
        prior = {(view, at, 3)}
        bounds_audit.assigned("window", step, prior, views, {(("atmost", end), at, 0), (view, end, -1)})
        for name, claim in (("reversed", (("atmost", at), end, 0)),
                            ("wrong source", (("atmost", end), view, 0)),
                            ("self order", (("atmost", end), end, 0)),
                            ("slack", (("atmost", end), at, 1)),
                            ("inflated bound", (view, end, 0))):
            with self.subTest(name=name), \
                    self.assertRaisesRegex(IRInvariantError, "bounds assignment validation"):
                bounds_audit.assigned("window", step, prior, views, (claim,))
        with self.assertRaisesRegex(IRInvariantError, "bounds assignment validation"):
            bounds_audit.assigned("window", step, set(), views, ((view, end, -1),))

    def test_order_survives_only_moves_apart(self):
        fn = function("""mut low = at
    if low + 4 > s.len { return 0 }
    mut end = low + 4
    low += 1
    end -= 1
    end += 1
    low -= 1
    let part = s[low..end]
    return part.len""")
        low, end = fn.children[0].attrs["binding"], fn.children[2].attrs["binding"]
        fact = (("atmost", end), low, 0)
        raise_low, lower_end, raise_end, lower_low = fn.children[3:7]
        for statement, survives in ((raise_low, False), (lower_end, False), (raise_end, True), (lower_low, True)):
            with self.subTest(statement=statement.value, survives=survives):
                self.assertEqual(bounds_facts.fact_survives(fact, statement, may_write, set()), survives)
        for taken in ({low}, {end}):
            with self.subTest(taken=taken):
                self.assertFalse(bounds_facts.fact_survives(
                    fact, raise_end, lambda node, key: bounds_facts.may_write_index(node, key, taken), taken))
        with self.assertRaisesRegex(IRInvariantError, "bounds fact retention"):
            bounds_audit.retained("window", (raise_low,), {fact})
        with self.assertRaisesRegex(IRInvariantError, "bounds fact retention"):
            bounds_audit.retained("window", (lower_end,), {fact})
        bounds_audit.retained("window", (raise_end, lower_low), {fact})


if __name__ == "__main__":
    unittest.main()
