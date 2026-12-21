"""Call-result bounds must survive replay independently of the optimizer cache."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.ir import bounds_facts, pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


SOURCE = """fn clamp(s: []u8, i: usize) -> usize {
    if i < s.len { return i }
    return s.len - 1
}
fn probe(s: []u8, other: []u8, i: usize) -> u8 {
    return s[clamp(s, i)]
}
export extern "C" fn entry(i: usize) -> u8 { return probe("a", "abcd", i) }
"""


class NativeCallBoundsAuditTests(unittest.TestCase):
    def program(self, source):
        with TemporaryDirectory() as folder:
            path = Path(folder, "probe.crk")
            path.write_text(source)
            return checked(path)

    def test_return_proofs_preserve_native_artifacts(self):
        for source in (SOURCE, SOURCE.replace("return s[clamp(s, i)]", "let at = clamp(s, i) return s[at]"),
                       SOURCE.replace("if i < s.len { return i }", "if i >= s.len { return s.len - 1 }").replace(
                           "\n    return s.len - 1", "\n    return i")):
            with self.subTest(source=source):
                ir = self.program(source)
                plain = CBackend(ir).generate()[0]
                with pass_verify.verification("native"):
                    self.assertEqual(CBackend(ir).generate()[0], plain)

    def test_forged_cache_cannot_certify_unbounded_return(self):
        for index in ("return s[clamp(s, i)]", "let at = clamp(s, i) return s[at]"):
            for bad in ("return s.len", "return s.len - 0", "return i"):
                with self.subTest(index=index, bad=bad):
                    ir = self.program(SOURCE.replace("return s.len - 1", bad).replace("return s[clamp(s, i)]", index))
                    with patch.object(bounds_facts, "result_below_parameters", return_value={0}), \
                         pass_verify.verification("native"), self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
                        CBackend(ir).generate()

    def test_guard_does_not_cover_a_later_reassignment(self):
        changed = SOURCE.replace("if i < s.len { return i }", """
    mut at = i
    if at < s.len {
        at = s.len
        return at
    }""")
        ir = self.program(changed)
        with patch.object(bounds_facts, "result_below_parameters", return_value={0}), \
             pass_verify.verification("native"), self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
            CBackend(ir).generate()

    def test_direct_call_must_use_the_indexed_slice(self):
        ir = self.program(SOURCE.replace("clamp(s, i)", "clamp(other, i)"))
        with patch.object(bounds_facts, "call_index_proven", return_value=True), \
             pass_verify.verification("native"), self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
            CBackend(ir).generate()

    def test_fact_cannot_name_an_unrelated_local(self):
        ir = self.program(SOURCE.replace("return s[clamp(s, i)]", "let at = clamp(s, i) return s[at]"))
        original = bounds_facts.call_result_facts

        def forged(*args):
            return frozenset((view, -1, slack) for view, _, slack in original(*args))

        with patch.object(bounds_facts, "call_result_facts", forged), \
             pass_verify.verification("native"), self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
            CBackend(ir).generate()
