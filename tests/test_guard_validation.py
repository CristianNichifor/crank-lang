"""Inject incorrect range proofs between normalization and both code generators."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import BOOL, Node, Ty
from crank_lang.ir import bounds_facts
from crank_lang.ir.guard_validation import valid_comparison, valid_offset
from crank_lang.tooling.bounds_report import _sites
from tools.checks.conformance import checked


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
