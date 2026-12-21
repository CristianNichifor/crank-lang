"""Inject incorrect range proofs between normalization and both code generators."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm import direct_wasm_memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import BOOL, Node, Ty
from crank_lang.ir import bounds_facts, pass_verify
from crank_lang.ir.guard_validation import valid_comparison, valid_offset
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.tooling.bounds_report import _sites
from tools.checks.conformance import checked
from test_native_bounds_facts import function_bodies


USIZE = Ty("usize")


def expression(kind, value, *children, ty=USIZE, **attrs):
    return Node(kind, None, value, list(children), {"resolved": ty, **attrs})


class GuardValidationTests(unittest.TestCase):
    def setUp(self):
        self.i = expression("name", "i", binding=1)
        self.j = expression("name", "j", binding=2)
        self.cmp = expression("binary", "<", self.i, self.j, ty=BOOL)

    def test_exact_polarity_order_and_strictness(self):
        # Both outcomes of every supported comparison, including the equality boundary.
        for op, positive, negative in [
            ("<", "<", "<="), ("<=", "<=", "<"), (">", "<", "<="), (">=", "<=", "<"),
            ("==", "==", "!="), ("!=", "!=", "=="),
        ]:
            self.cmp.value = op
            for holds in (True, False):
                swapped = op not in ("==", "!=") and op.startswith(">") == holds
                for left, right in ((self.i, self.j), (self.j, self.i)):
                    for relation in ("<", "<=", "==", "!=", ">", ">="):
                        expected = (left is self.j) == swapped and relation == (positive if holds else negative)
                        with self.subTest(op=op, holds=holds, relation=relation, swapped=left is self.j):
                            self.assertIs(valid_comparison(self.cmp, holds, self.cmp, holds,
                                                           left, relation, right), expected)

    def test_short_circuit_stale_and_detached_nodes(self):
        other = expression("name", "flag", ty=BOOL, binding=3)
        negative = expression("prefix", "!", self.cmp, ty=BOOL)
        root = expression("binary", "or", other, negative, ty=BOOL)
        proof = (self.cmp, True, self.i, "<", self.j)
        self.assertTrue(valid_comparison(root, False, *proof))
        self.assertFalse(valid_comparison(root, True, *proof))
        self.assertFalse(valid_comparison(root, False, *deepcopy(proof)))
        self.assertFalse(valid_comparison(root, False, self.cmp, True, deepcopy(self.i), "<", self.j))
        self.assertFalse(valid_comparison(root, False, self.cmp, False, self.j, "<=", self.i))
        root.value = "and"
        self.assertFalse(valid_comparison(root, False, *proof))
        root.value = "or"
        self.i.attrs["resolved"] = Ty("f64")
        self.assertFalse(valid_comparison(root, False, *proof))

    def test_bounded_boolean_search_rejects_missing_or_malformed_nodes(self):
        root = self.cmp
        for _ in range(63):
            root = expression("prefix", "!", root, ty=BOOL)
        proof = (self.cmp, True, self.i, "<", self.j)
        self.assertTrue(valid_comparison(root, False, *proof))
        self.assertFalse(valid_comparison(expression("prefix", "!", root, ty=BOOL), True, *proof))
        for bad in (None, [], expression("prefix", "!", ty=BOOL),
                    expression("binary", "and", self.cmp, ty=BOOL)):
            self.assertFalse(valid_comparison(bad, True, *proof))
        self.assertFalse(valid_comparison(self.cmp, 1, *proof))
        self.cmp.value = []
        self.assertFalse(valid_comparison(self.cmp, True, *proof))

    def test_only_one_matching_binding_and_checked_additions(self):
        one = expression("literal", 1)
        field = expression("member", "pos", expression("name", "cursor", ty=Ty("Cursor"), binding=0))
        chain = expression("binary", "+", one, expression("binary", "+", field, one))
        self.assertTrue(valid_offset(chain, (0, "pos"), 2))
        for wrong in ((False, "pos"), (1, "pos"), (0, "end"), 0, None):
            self.assertFalse(valid_offset(chain, wrong, 2))
        for bad in (-1, 0, 3, 1.0, True, 2**64, None):
            self.assertFalse(valid_offset(chain, (0, "pos"), bad))
        for node in (None, self.j, expression("binary", "-", self.i, one),
                     expression("binary", "+", self.i, self.j), expression("binary", "+", self.i),
                     expression("binary", "+", self.i, expression("literal", True)),
                     expression("binary", "+", self.i, expression("literal", 1, ty=Ty("i64")))):
            self.assertFalse(valid_offset(node, 1, 1))
        self.assertFalse(valid_offset(self.i, True, 0))
        field.value = "len"
        self.assertFalse(valid_offset(chain, (0, "len"), 2))

    def test_offset_counts_additions_and_bindings_across_both_branches(self):
        def add(a, b):
            return expression("binary", "+", a, b)

        one = expression("literal", 1)
        pair = add(one, one)
        four = add(pair, pair)
        eight = add(add(self.i, four), four)
        self.assertTrue(valid_offset(eight, 1, 8))
        # Neither branch alone exceeds eight operations. Count shared nodes
        # at every occurrence, just as evaluating the original tree does.
        nine = add(add(self.i, four), add(one, four))
        self.assertFalse(valid_offset(nine, 1, 9))
        self.assertFalse(valid_offset(four, 1, 4))
        for extra in (self.i, self.j, expression("literal", -1), expression("call", "next")):
            self.assertFalse(valid_offset(add(add(self.i, one), add(one, extra)), 1, 2))
        field = expression("member", "pos", expression("name", "cursor", ty=Ty("Cursor"), binding=0))
        self.assertTrue(valid_offset(add(pair, add(field, four)), (0, "pos"), 6))
        pair.attrs["resolved"] = Ty("i64")
        self.assertFalse(valid_offset(eight, 1, 8))

    def test_offset_depth_and_usize_overflow(self):
        chain = self.i
        for _ in range(8):
            chain = expression("binary", "+", chain, expression("literal", 1))
        self.assertTrue(valid_offset(chain, 1, 8))
        self.assertFalse(valid_offset(expression("binary", "+", chain, expression("literal", 1)), 1, 9))
        high = expression("binary", "+", self.i, expression("literal", 2**64 - 1))
        self.assertTrue(valid_offset(high, 1, 2**64 - 1))
        overflow = expression("binary", "+", high, expression("literal", 1))
        self.assertFalse(valid_offset(overflow, 1, 0))
        self.assertFalse(valid_offset(overflow, 1, 2**64))


class InjectedProofTests(unittest.TestCase):
    @staticmethod
    def program(guard, index):
        # A loop makes Direct cache the slice descriptor, so both backends
        # can use the proof. Only this read can produce R004.
        source = f'''fn probe(s: []u8, i: usize) -> u8 {{
    while {guard} {{ return s[{index}] }}
    return 0
}}
export extern "C" fn probe_at(i: usize) -> u8 {{ return probe("1234", i) }}
'''
        with TemporaryDirectory() as folder:
            path = Path(folder) / "probe.crk"
            path.write_text(source)
            return checked(path)

    def assert_checked(self, ir, expected):
        self.assertEqual(_sites(CBackend(ir))[2], int(expected))
        direct = DirectWasmBackend(ir, inline_calls=False)
        direct.trap_reports = True
        binary, _ = direct.generate()
        self.assertEqual(b"R004" in binary, expected)

    def test_a_proof_from_a_different_lowering_cannot_clear_the_check(self):
        ir = self.program("!(i >= s.len)", "i")
        self.assert_checked(ir, False)
        normalizer = bounds_facts.normalized_guards
        comparisons = normalizer.comparisons

        def detached(root, holds):
            return comparisons(deepcopy(root), holds)

        with patch.object(normalizer, "comparisons", side_effect=detached):
            self.assert_checked(ir, True)

    def test_stricter_comparison_cannot_prove_the_endpoint(self):
        ir = self.program("!(i > s.len)", "i")
        normalizer = bounds_facts.normalized_guards
        comparisons = normalizer.comparisons

        def stricter(root, holds):
            for item, truth, left, relation, right in comparisons(root, holds):
                yield item, truth, left, "<" if relation == "<=" else relation, right

        with patch.object(normalizer, "comparisons", side_effect=stricter) as injected:
            self.assert_checked(ir, True)
            self.assertTrue(injected.called)

    def test_parenthesized_literal_subtrees_on_either_side(self):
        for guard in ("i + (0 + 1) < s.len", "(0 + 1) + i < s.len", "(0 + i) + (0 + 1) < s.len"):
            with self.subTest(guard=guard):
                self.assert_checked(self.program(guard, "i + 1"), False)
                self.assert_checked(self.program(guard, "i + 2"), True)

    def test_wrong_offset_restores_checks_even_for_a_valid_guard(self):
        ir = self.program("!(i + (1 + 1) >= s.len)", "i + 2")
        too_far = self.program("!(i + (1 + 1) >= s.len)", "i + 3")
        self.assert_checked(ir, False)
        normalizer = bounds_facts.normalized_guards
        offset_index = normalizer.offset_index

        def inflated(item, index_key):
            proposed = offset_index(item, index_key)
            return (proposed[0], proposed[1] + 1) if proposed else None

        with patch.object(normalizer, "offset_index", side_effect=inflated) as injected:
            self.assert_checked(ir, True)
            self.assert_checked(too_far, True)
            self.assertTrue(injected.called)

    def test_substituted_operands_and_deltas_cannot_reach_the_emitters(self):
        ir = self.program("i + 1 < s.len", "i + 1")
        self.assert_checked(ir, False)
        for substitute in (lambda item: (deepcopy(item), 1), lambda item: (item, 0),
                           lambda item: (item, True), lambda item: (item, 2), lambda item: ()):
            def propose(proven, view, index):
                return substitute(index.children[0])

            with patch.object(bounds_facts, "_view_index_proven", side_effect=propose) as injected:
                self.assert_checked(ir, True)
                self.assertTrue(injected.called)

    def test_a_forged_element_proof_cannot_ignore_the_bound_or_the_floor(self):
        for guard, index in (("i <= s.len", "i"), ("i < s.len", "i + 1"), ("i <= s.len", "i - 1")):
            def propose(proven, view, access):
                if access.kind == "name":
                    return access, 0
                return access.children[0], 1 if access.value == "+" else -1

            with self.subTest(index=index), patch.object(bounds_facts, "_view_index_proven", side_effect=propose):
                self.assert_checked(self.program(guard, index), True)

    def test_unrelated_views_and_inflated_minima_cannot_discharge_a_check(self):
        i = expression("name", "i", binding=7)
        facts = {(1, 7, 0), (("atleast", 3), 1, 0), (("covers", 2), 1, 0),
                 (("covers", 1), 2, 0), (("covers", 3), 2, 0)}
        prove = bounds_facts.view_index_proven
        length = bounds_facts.minimum_view_length
        self.assertEqual(prove(facts, 3, i), (i, 0))
        self.assertEqual(length(facts, 3), 3)
        with patch.object(bounds_facts, "shorter_views", return_value=[1]):
            self.assertIsNone(prove(facts, 4, i))
            self.assertEqual(length(facts, 4), 0)
        with patch.object(bounds_facts, "_direct_minimum_length", return_value=4):
            self.assertEqual(length(facts, 3), 0)
            self.assertIsNone(prove(facts, 3, expression("literal", 3)))
            self.assertIsNone(prove(facts - {(1, 7, 0)} | {(("limit", 4), 7, 0)}, 3, i))

    def test_valid_chains_limits_and_empty_tails_still_remove_checks(self):
        path = Path(__file__).parent / "pass" / "validated-slice-proofs.crk"
        code, _ = CBackend(checked(path)).generate()
        bodies = function_bodies(code, ("descending", "limited", "tail"))
        self.assertNotIn("uni_index(", bodies["descending"])
        self.assertNotIn("uni_index(", bodies["limited"])
        self.assertNotIn("uni_range(", bodies["tail"])

    def test_native_range_checks_reject_unordered_or_unbounded_endpoints(self):
        source = """fn probe(s: []u8, a: usize, b: usize) -> usize {
    if b <= s.len { return s[a..b].len }
    return 0
}
fn tail(s: []u8, b: usize) -> usize {
    if b <= s.len { return s[b..b].len }
    return 0
}
fn prefix(s: []u8, b: usize) -> usize {
    if 0 < s.len { return s[0..b].len }
    return 0
}
fn main() { print(probe("Hi", 0, 1), tail("Hi", 2), prefix("Hi", 0)) }
"""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "probe.crk"
            path.write_text(source)
            ir = checked(path)
        with patch.object(bounds_facts, "_range_candidate", return_value=True) as injected:
            code, _ = CBackend(ir).generate()
            bodies = function_bodies(code, ("probe", "tail", "prefix"))
            self.assertGreaterEqual(injected.call_count, 3)
            self.assertIn("uni_range(", bodies["probe"])
            self.assertNotIn("uni_range(", bodies["tail"])
            self.assertIn("uni_range(", bodies["prefix"])

    @staticmethod
    def loop_program(body):
        source = f"""fn advance(i: mut usize) -> bool {{
    i += 1
    return false
}}
fn probe(s: []u8, start: usize) -> u8 {{
    mut i = start
    if i >= s.len {{ return 0 }}
    while {body}
    return s[i]
}}
export extern "C" fn probe_at(i: usize) -> u8 {{ return probe("1234", i) }}
"""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "probe.crk"
            path.write_text(source)
            return checked(path)

    def test_injected_entry_proof_cannot_ignore_failing_edges_or_a_lend(self):
        def trust_entry(loop, entry, end, written):
            self.assertTrue(entry)
            return entry

        cases = [
            ("i + 1 < s.len { i += 1 }", False),
            ("i < s.len { i += 1 }", True),
            ("advance(mut i) { assert(i < s.len) }", True),
            ("i < s.len { i += 1\n if i == s.len { break }\n i -= 1 }", True),
            ("i < s.len { i += 1\n if i == s.len { continue }\n i -= 1 }", True),
        ]
        for body, retained in cases:
            ir = self.loop_program(body)
            with self.subTest(body=body), patch.object(bounds_facts, "_loop_candidates",
                                                       side_effect=trust_entry) as injected:
                self.assert_checked(ir, retained)
                self.assertGreaterEqual(injected.call_count, 2)

    def test_escaped_loop_cannot_prove_a_false_condition(self):
        i = expression("name", "i", binding=2)
        view = expression("name", "s", ty=Ty("slice"), binding=1)
        length = expression("member", "len", view)
        condition = expression("binary", ">=", i, length, ty=BOOL)
        jump = expression("break", "outer")
        inner = expression("while", None, condition, body=[jump])
        loop = expression("while", None, condition, label="outer", body=[inner])
        with patch.object(bounds_facts, "jumps_to", return_value=False):
            def after():
                return bounds_facts.facts_after_statement(loop, frozenset(), {1}, {}, lambda *_: False)

            self.assertFalse(after())
            jump.value = None
            self.assertIn((1, 2, 0), after())

    def test_condition_lending_a_record_blocks_its_field_bound(self):
        record = expression("name", "state", binding=2, ty=Ty("Cursor"))
        lend = expression("prefix", "mut", record)
        call = expression("call", None, expression("name", "step"), lend, ty=BOOL)
        wrapped = expression("record", None, fields={"flag": call})
        loop = expression("while", None, expression("member", "flag", wrapped, ty=BOOL), body=[])
        field = (1, (2, "position"), 0)
        other = (1, (3, "position"), 0)
        both = {field, other}
        with patch.object(bounds_facts, "_loop_candidates", return_value=both):
            result = bounds_facts.loop_invariant_facts(loop, both, both, lambda *_: False)
        self.assertEqual(result, {other})

    def test_defers_and_missing_entry_proofs_block_body_facts(self):
        loop = expression("while", None, expression("literal", True, ty=BOOL), body=[])
        end = {(1, 2, 0)}
        with patch.object(bounds_facts, "_loop_candidates", return_value=end):
            def invariant(entry):
                return bounds_facts.loop_invariant_facts(loop, entry, end, lambda *_: False)

            self.assertFalse(invariant(set()))
            self.assertFalse(invariant({(1, 2, -1)}))
            self.assertEqual(invariant({(1, 2, 1)}), end)
            loop.attrs["body"].append(expression("defer", None))
            self.assertFalse(invariant(end))


class ValidatedUseTests(unittest.TestCase):
    def test_bad_array_proposals_cannot_cross_the_endpoint_or_ignore_aliases(self):
        i = expression("name", "i", binding=2)
        access = expression("binary", "+", i, expression("literal", 1))
        facts = {(("limit", 3), 2, 0)}
        with patch.object(bounds_facts, "_array_candidate", return_value=True):
            prove = bounds_facts.array_index_proven
            self.assertTrue(prove(facts, access, 4, ()))
            self.assertFalse(prove(facts, access, 3, ()))
            self.assertFalse(prove(facts, access, 4, {2}))
            self.assertFalse(prove(facts, expression("literal", 4), 4, ()))
            self.assertFalse(prove(facts, expression("literal", True), 4, ()))
            i.attrs["binding"] = 3
            self.assertFalse(prove(facts, access, 4, ()))

    def test_step_recomputes_extrema_for_limits_and_lengths(self):
        target = expression("name", "i", binding=2)
        delta = expression("literal", 1)
        step = expression("assign", "+=", target, delta)
        with patch.object(bounds_facts, "_step_candidate", return_value=True):
            prove = bounds_facts.exact_step
            self.assertTrue(prove(step, {(("limit", 2**64 - 1), 2, 0)}))
            self.assertFalse(prove(step, {(("limit", 2**64), 2, 0)}))
            self.assertFalse(prove(step, {(("lower", 1), 2, 0)}))
            self.assertFalse(prove(step, {(1, 3, 0)}))
            delta.value = 2**63
            self.assertTrue(prove(step, {(1, 2, -1)}))
            delta.value += 1
            self.assertFalse(prove(step, {(1, 2, -1)}))
            self.assertTrue(prove(step, {(1, 2, 0)}))
            delta.value = True
            self.assertFalse(prove(step, {(1, 2, 0)}))

    def test_invalid_proposals_retain_both_traps_in_both_emitters(self):
        source = """fn probe(start: usize) -> u8 {
    let a = [3]u8 { 1, 2, 3 }
    mut i = start
    i += 1
    return a[i]
}

export extern "C" fn probe_at(i: usize) -> u8 { return probe(i) }
"""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "probe.crk"
            path.write_text(source)
            ir = checked(path)
        with patch.object(bounds_facts, "_array_candidate", return_value=True) as array, \
                patch.object(bounds_facts, "_step_candidate", return_value=True) as step:
            c, _ = CBackend(ir).generate()
            direct = DirectWasmBackend(ir, inline_calls=False)
            direct.trap_reports = True
            binary, _ = direct.generate()
            self.assertTrue(array.called and step.called)
            c = function_bodies(c, ["probe"])["probe"]
            self.assertIn("uni_checked_usize_add(", c)
            self.assertIn("uni_index(", c)
            self.assertIn(b"R002", binary)
            self.assertIn(b"R004", binary)


class BoundsAuditTests(unittest.TestCase):
    @staticmethod
    def transition_program(exit_statement, update):
        source = f"""fn probe(s: []u8, start: usize) -> u8 {{
    mut i = start
    while i > s.len {{ break }}
    if i >= s.len {{ {exit_statement} }}
    {update}
    return s[i]
}}
export extern "C" fn probe_at(i: usize) -> u8 {{ return probe("1234", i) }}
"""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "transition.crk"
            path.write_text(source)
            return checked(path)

    def test_backend_bounds_audit_rejects_a_retained_fact_after_assignment(self):
        ir = self.transition_program("return 0", "i += 4")
        for backend, target in ((CBackend, "native"), (DirectWasmBackend, "direct-wasm")):
            with self.subTest(target=target), pass_verify.verification(target):
                backend(ir).generate()
                with patch.object(bounds_facts, "fact_survives", return_value=True), \
                     patch.object(direct_wasm_memory, "fact_survives", return_value=True), \
                     self.assertRaises(IRInvariantError) as error:
                    backend(ir).generate()
                self.assertIn("bounds fact retention", error.exception.diagnostic.message)
                self.assertIn("function probe", error.exception.diagnostic.message)
                self.assertEqual(error.exception.diagnostic.token.line, 5)

    def test_backend_bounds_audit_rejects_removing_an_enforcing_exit(self):
        ir = self.transition_program("i += 1", "")
        original = bounds_facts.facts_after_statement

        def assume_exit(node, kept, views, remaining, written):
            if node.kind == "if" and not node.attrs.get("match_scope"):
                return kept | bounds_facts.bound_facts(node.children[0], views, remaining, holds=False)
            return original(node, kept, views, remaining, written)

        for backend, target in ((CBackend, "native"), (DirectWasmBackend, "direct-wasm")):
            with self.subTest(target=target), pass_verify.verification(target):
                backend(ir).generate()
                with patch.object(bounds_facts, "facts_after_statement", side_effect=assume_exit), \
                     patch.object(direct_wasm_memory, "facts_after_statement", side_effect=assume_exit), \
                     self.assertRaises(IRInvariantError) as error:
                    backend(ir).generate()
                self.assertIn("bounds guard dominance", error.exception.diagnostic.message)
                self.assertIn("function probe", error.exception.diagnostic.message)
                self.assertEqual(error.exception.diagnostic.token.line, 4)

    def test_backend_bounds_audit_rejects_an_unsupported_unchecked_access(self):
        ir = InjectedProofTests.program("i <= s.len", "i")

        def unchecked(_proven, _view, index):
            return index, 0

        for backend, target in ((CBackend, "native"), (DirectWasmBackend, "direct-wasm")):
            with self.subTest(target=target), pass_verify.verification(target):
                backend(ir).generate()
                with patch.object(bounds_facts, "view_index_proven", side_effect=unchecked), \
                     patch.object(direct_wasm_memory, "view_index_proven", side_effect=unchecked), \
                     self.assertRaises(IRInvariantError) as error:
                    backend(ir).generate()
                self.assertIn("bounds element validation", error.exception.diagnostic.message)
                self.assertEqual(error.exception.diagnostic.token.line, 2)

    def test_backend_bounds_audit_rechecks_the_enforcing_comparison(self):
        ir = self.transition_program("return 0", "")
        original = bounds_facts.facts_after_statement

        def tighten(node, kept, *args):
            derived = original(node, kept, *args)
            if node.kind == "if" and not node.attrs.get("match_scope"):
                return kept | {(view, index, slack + 1) for view, index, slack in derived - kept}
            return derived

        for backend, target in ((CBackend, "native"), (DirectWasmBackend, "direct-wasm")):
            with self.subTest(target=target), pass_verify.verification(target):
                with patch.object(bounds_facts, "facts_after_statement", side_effect=tighten), \
                     patch.object(direct_wasm_memory, "facts_after_statement", side_effect=tighten), \
                     self.assertRaises(IRInvariantError) as error:
                    backend(ir).generate()
                self.assertIn("bounds guard validation", error.exception.diagnostic.message)
                self.assertEqual(error.exception.diagnostic.token.line, 4)

    def test_bounds_verification_leaves_emission_unchanged(self):
        fixture = Path(__file__).parent / "pass" / "stable-length-guards.crk"
        ir = checked(fixture)
        for backend, target in ((CBackend, "native"), (DirectWasmBackend, "direct-wasm")):
            with self.subTest(target=target):
                plain = backend(ir).generate()[0]
                with pass_verify.verification(target):
                    self.assertEqual(backend(ir).generate()[0], plain)
