"""Corrupt backend bounds decisions after the optimization proof has run."""

from functools import wraps
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_bounds
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm import body_verify, direct_wasm, direct_wasm_memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import drop_masked_range_checks
from crank_lang.ir import bounds_audit, bounds_facts, pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from test_codepoint_step import guard, masked
from test_repeated_index import SOURCE as REPEATED_SOURCE
from tools.checks.conformance import checked


ASSIGNED = """fn probe(s: []u8, a: usize, b: usize) -> u8 {
    let end = s.len
    mut lower: usize = 1
    if a >= end { return 0 }
    while b < s.len - a {
        let total = a + b
        let copied = total
        lower = copied
        return s[lower]
    }
    return 0
}
export extern "C" fn entry(a: usize, b: usize) -> u8 { return probe("1234", a, b) }
"""
ARRAY = """export extern "C" fn probe(i: usize) -> u8 {
    let a = [4]u8 { 1, 2, 3, 4 }
    return a[i]
}
"""
RANGE = """fn probe(s: []u8, a: usize, b: usize) -> usize {
    if b <= s.len { return s[a..b].len }
    return 0
}
export extern "C" fn entry(a: usize, b: usize) -> usize { return probe("1234", a, b) }
"""
COUNTED = """fn probe(s: []u8, start: usize, other: usize, count: usize) -> usize {
    return s[start..other + count].len
}
export extern "C" fn entry(a: usize, b: usize, c: usize) -> usize { return probe("1234", a, b, c) }
"""
MASK = """export extern "C" fn probe(i: usize) -> u8 {
    let a = [4]u8 { 1, 2, 3, 4 }
    let at = i & 7
    return a[at]
}
"""
SLICE = """fn probe(s: []u8, i: usize) -> u8 {
    if s.len < 4 { return 0 }
    return s[i & 7]
}
export extern "C" fn entry(i: usize) -> u8 { return probe("1234", i) }
"""


class BackendBoundsAuditTests(unittest.TestCase):
    def program(self, source):
        with TemporaryDirectory() as directory:
            path = Path(directory, "probe.crk")
            path.write_text(source)
            return checked(path)

    def rejected(self, backend, target, ir, stage, line, *, no_trap=False):
        with pass_verify.verification(target), self.assertRaises(IRInvariantError) as error:
            emitter = backend(ir)
            emitter.no_trap = no_trap
            emitter.generate()
        diagnostic = error.exception.diagnostic
        self.assertIn(stage, diagnostic.message)
        self.assertIn(target, diagnostic.message)
        self.assertIn("function probe", diagnostic.message)
        self.assertEqual(diagnostic.token.line, line)

    def test_assignment_proofs_require_the_original_rhs_and_live_slack(self):
        for backend, target, rules in ((CBackend, "native", bounds_facts),
                                       (DirectWasmBackend, "direct-wasm", direct_wasm_memory)):
            for producer, line in (("length_fact", 2), ("floor_fact", 3), ("sum_fact", 6),
                                   ("copy_facts", 7), ("copy_facts", 8)):
                original = getattr(rules, producer)

                def forged(node, *args):
                    fact = original(node, *args)
                    if not fact or node.token.line != line:
                        return fact
                    if producer == "copy_facts":
                        return frozenset((relation, key, slack + 1) for relation, key, slack in fact)
                    relation, key, slack = fact
                    if producer == "floor_fact":
                        return ("lower", relation[1] + 1), key, slack
                    return relation, key, slack + 1

                with self.subTest(target=target, producer=producer, line=line), patch.object(rules, producer, forged):
                    self.rejected(backend, target, self.program(ASSIGNED), "bounds assignment validation", line)

    def test_array_candidate_cannot_bypass_the_final_validation(self):
        ir = self.program(ARRAY)
        with patch.object(bounds_facts, "array_index_proven", return_value=True), \
             patch.object(direct_wasm_memory, "array_index_proven", return_value=True):
            self.rejected(CBackend, "native", ir, "bounds array validation", 3)
            self.rejected(DirectWasmBackend, "direct-wasm", ir, "bounds array validation", 3)

    def test_c_range_elision_requires_endpoint_order(self):
        ir = self.program(RANGE)
        with patch.object(CBackend, "proven_range", return_value=True):
            self.rejected(CBackend, "native", ir, "bounds range validation", 2)

    def test_c_combined_range_guard_requires_the_same_start(self):
        ir = self.program(COUNTED)
        with patch.object(CBackend, "counted_end", lambda _self, _start, end: end.children[1]):
            self.rejected(CBackend, "native", ir, "bounds counted-range validation", 2)

    def test_direct_mask_cannot_claim_a_smaller_initializer(self):
        ir = self.program(MASK)
        original = direct_wasm_memory.masked_limit

        def forged(node):
            return 3 if original(node) == 7 else original(node)

        with patch.object(direct_wasm_memory, "masked_limit", side_effect=forged):
            self.rejected(DirectWasmBackend, "direct-wasm", ir, "bounds mask validation", 4)

    def test_no_trap_slice_index_requires_a_live_length_floor(self):
        ir = self.program(SLICE)
        with patch.object(bounds_facts, "minimum_view_length", return_value=8), \
             patch.object(direct_wasm_memory, "minimum_view_length", return_value=8):
            self.rejected(CBackend, "native", ir, "bounds interval validation", 3, no_trap=True)
            self.rejected(DirectWasmBackend, "direct-wasm", ir, "bounds interval validation", 3, no_trap=True)

    def test_wasm_bytecode_mask_guard_cannot_be_removed_at_the_bound(self):
        allowed = masked(3, 4)
        after = drop_masked_range_checks(allowed)
        self.assertNotEqual(after, allowed)
        body_verify.wasm_mask_rewrite("probe", None, allowed, after)
        before = masked(4, 4)
        with self.assertRaisesRegex(IRInvariantError, "Wasm masked range validation"):
            body_verify.wasm_mask_rewrite("probe", None, before, before.replace(guard(1, 4), b"", 1))

    def test_c_repeated_store_cannot_reuse_a_different_index(self):
        ir = self.program(REPEATED_SOURCE.replace("nodes[a].right", "nodes[b].right"))
        original = CBackend.scalar_element_store

        def forged(emitter, node):
            store = original(emitter, node)
            if store is not None:
                return store[0], "a", store[2]
            return None

        with pass_verify.verification("native"), patch.object(CBackend, "scalar_element_store", forged), \
             self.assertRaisesRegex(IRInvariantError, "bounds repeated-buffer validation"):
            CBackend(ir).generate()

    def test_direct_pipeline_audits_the_masked_range_rewrite(self):
        original = direct_wasm.drop_masked_range_checks

        @wraps(original)
        def forged(body):
            return original(body) + b"\x01"  # A valid nop, unrelated to any mask proof.

        with patch.object(direct_wasm, "drop_masked_range_checks", forged):
            with pass_verify.verification("direct-wasm"), \
                 self.assertRaisesRegex(IRInvariantError, "Wasm masked range validation"):
                DirectWasmBackend(self.program(ARRAY)).generate()

    def test_supported_proofs_keep_identical_artifacts_with_audit(self):
        cases = (
            (CBackend, "native", ASSIGNED, False),
            (DirectWasmBackend, "direct-wasm", ASSIGNED, False),
            (CBackend, "native", RANGE.replace("s[a..b]", "s[0..b]"), False),
            (CBackend, "native", REPEATED_SOURCE, False),
            (CBackend, "native", COUNTED.replace("other + count", "start + count"), False),
            (CBackend, "native", COUNTED.replace("start..other", "0..0"), False),
            (DirectWasmBackend, "direct-wasm", MASK.replace("i & 7", "i & 3"), False),
            (CBackend, "native", SLICE.replace("i & 7", "i & 3"), True),
            (DirectWasmBackend, "direct-wasm", SLICE.replace("i & 7", "i & 3"), True),
        )
        for backend, target, source, no_trap in cases:
            with self.subTest(target=target, source=source):
                ir = self.program(source)
                plain = backend(ir)
                plain.no_trap = no_trap
                expected = plain.generate()[0]
                with pass_verify.verification(target):
                    verified = backend(ir)
                    verified.no_trap = no_trap
                    self.assertEqual(verified.generate()[0], expected)
