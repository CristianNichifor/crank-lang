"""A name bound to a guarded index plus or minus a literal keeps the shifted bound."""
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from crank_lang.backends.c.backend import CBackend  # noqa: E402
from crank_lang.backends.direct_wasm import direct_wasm_memory  # noqa: E402
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend  # noqa: E402
from crank_lang.ir import bounds_audit, bounds_facts, pass_verify  # noqa: E402
from crank_lang.ir.ir_verify import IRInvariantError  # noqa: E402
import test_direct_index_proof_aliasing as direct_cases  # noqa: E402
import test_direct_wasm as scalar  # noqa: E402
import test_native_index_proof_aliasing as native_cases  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402


SOURCE = """fn probe(s: []u8, other: []u8, i: usize, d: usize) -> u8 {
    %s
}
export extern "C" fn entry(i: usize, d: usize) -> u8 { return probe("1234", "12", i, d) }
"""
BACKENDS = ((CBackend, "native", bounds_facts), (DirectWasmBackend, "direct-wasm", direct_wasm_memory))
PREVIOUS = "if i <= s.len { let j = i - 1 return s[j] } return 0"
NEXT = "if i + 1 < s.len { let j = i + 1 return s[j] } return 0"
REJECTED = "bounds assignment validation"

SLICE_CASES = {
    'previous': "if start <= data.len { let j = start - 1  return data[j] }  return 0",
    'next': "if start + 1 < data.len { let j = start + 1  return data[j] }  return 0",
    'past_previous': "if start <= data.len { let j = start - 1  return data[j + 1] }  return 0",
    'past_next': "if start < data.len { let j = start + 1  return data[j] }  return 0",
    'moved_after': "if start < data.len { mut j = start - 1  j += 4  return data[j] }  return 0",
}
ARRAY_CASES = {
    'array_previous': "if start <= 6 { let j = start - 1  return data[j] }  return 0",
    'array_past_next': "if start < 6 { let j = start + 1  return data[j] }  return 0",
}


def program(body):
    with TemporaryDirectory() as root:
        path = Path(root, "offset.crk")
        path.write_text(SOURCE % body)
        return checked(path)


def emitted(target, body):
    """The program `target` is asked to emit for `body`.

    Direct Wasm tracks bounds only for views whose fields it caches, and by
    default it caches only views read inside a loop. The `d != 0` guard adds
    no bounds fact, so the proof still has to come from `body`."""
    return program(f"while d != 0 {{ {body} }} return 0" if target == "direct-wasm" else body)


def parts(body):
    """The probe's assignment under test, its returned index and its parameters."""
    fn = program(body).functions["probe"]
    step, returned = fn.children[-2:]
    return step, returned.children[0].children[1], [item.attrs["binding"] for item in fn.attrs["params"]]


def elided(backend, target, ir):
    """How many element checks `backend` drops, each accepted by the audit."""
    with pass_verify.verification(target), \
            patch.object(bounds_audit, "element", wraps=bounds_audit.element) as accepted:
        emitter = backend(ir)
        emitter.no_trap = False
        emitter.generate()
    return accepted.call_count


class LiteralOffsetBoundsTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    def test_slack_moves_by_the_literal_for_binds_and_assignments(self):
        for prefix in ("let j = ", "mut j = ", "mut j = d j = "):
            for offset, before, after in (("- 1", -1, 0), ("- 3", 0, 3), ("+ 1", 1, 0), ("+ 2", 1, -1)):
                with self.subTest(prefix=prefix, offset=offset):
                    step, index, (view, _, source, _) = parts(f"{prefix}i {offset} return s[j]")
                    key = index.attrs["binding"]
                    prior = {(view, source, before)}
                    facts = bounds_facts.copy_facts(step, prior)
                    order = (("atmost", source), key, 0)
                    expected = {(view, key, after)}
                    if step.kind == "bind" and offset.startswith("-"):
                        expected.add(order)
                    elif step.kind == "bind":
                        expected.add((("atmost", key), source, 0))
                    self.assertEqual(facts, expected)
                    bounds_audit.assigned("probe", step, prior, {view}, facts)
                    proof = bounds_facts.view_index_proven(facts, view, index)
                    if after < 0:
                        self.assertIsNone(proof)
                    else:
                        bounds_audit.element("probe", index, view, facts, proof)
                    if offset.startswith("+"):
                        with self.assertRaisesRegex(IRInvariantError, REJECTED):
                            bounds_audit.assigned("probe", step, prior, {view}, {order})

    def test_literal_endpoints_move_only_inside_the_usize_range(self):
        top = bounds_facts.USIZE_MAX
        for offset, tag, before, after in (("- 1", "limit", 7, 6), ("+ 1", "limit", 7, 8),
                                           ("- 1", "lower", 7, 6), ("+ 1", "lower", 7, 8),
                                           ("- 1", "limit", 1, None), ("- 2", "lower", 1, None),
                                           ("+ 1", "limit", top, None), ("+ 1", "lower", top, None)):
            with self.subTest(offset=offset, tag=tag, before=before):
                step, index, (view, _, source, _) = parts(f"let j = i {offset} return s[j]")
                key = index.attrs["binding"]
                prior = {((tag, before), source, 0)}
                facts = bounds_facts.copy_facts(step, prior)
                moved = {fact for fact in facts if fact[0][0] == tag}
                self.assertEqual(moved, set() if after is None else {((tag, after), key, 0)})
                bounds_audit.assigned("probe", step, prior, {view}, facts)
                wrong = {((tag, before + (2 if offset.startswith("+") else -3)), key, 0)}
                with self.assertRaisesRegex(IRInvariantError, REJECTED):
                    bounds_audit.assigned("probe", step, prior, {view}, wrong)

    def test_unsupported_offsets_gain_no_fact(self):
        for body in ("let j = i - d return s[j]", "let j = i - 0 return s[j]", "let j = i * 1 return s[j]",
                     "let j = d - 1 return s[j]", "let j = i + 3 return s[j]",
                     "mut j = i j = j - 1 return s[j]"):
            with self.subTest(body=body):
                step, index, (view, _, source, _) = parts(body)
                key = index.attrs["binding"]
                prior = {(view, source, 0), (view, key, 0)}
                self.assertIsNone(bounds_facts.view_index_proven(bounds_facts.copy_facts(step, prior), view, index))
                with self.assertRaisesRegex(IRInvariantError, REJECTED):
                    bounds_audit.assigned("probe", step, prior, {view}, {(view, key, 0)})

    def test_untyped_arithmetic_has_no_proof(self):
        step, index, (view, _, source, _) = parts("let j = i - 1 return s[j]")
        prior = {(view, source, -1)}
        facts = bounds_facts.copy_facts(step, prior)
        value = step.children[0]
        for node in (value, *value.children):
            with self.subTest(kind=node.kind), patch.dict(node.attrs, {"resolved": None}):
                self.assertFalse(bounds_facts.copy_facts(step, prior))
                with self.assertRaisesRegex(IRInvariantError, REJECTED):
                    bounds_audit.assigned("probe", step, prior, {view}, facts)

    def test_audit_needs_the_live_source_fact(self):
        step, index, (view, other, source, _) = parts("let j = i - 1 return s[j]")
        claim = {(view, index.attrs["binding"], 0)}
        for prior in (set(), {(other, source, -1)}, {(view, source, -2)}):
            with self.subTest(prior=prior), self.assertRaisesRegex(IRInvariantError, REJECTED):
                bounds_audit.assigned("probe", step, prior, {view, other}, claim)

    def test_both_backends_drop_only_the_proven_check(self):
        dropped = (PREVIOUS, NEXT,
                   "if i <= s.len { mut j = d j = i - 1 return s[j] } return 0",
                   "if i < s.len { let j = i - 1 return s[j + 1] } return 0")
        kept = ("if i <= s.len { let j = i - 1 return s[j + 1] } return 0",
                "if i < s.len { let j = i + 1 return s[j] } return 0",
                "if i <= s.len { let j = i - d return s[j] } return 0",
                "if i <= s.len { let j = i - 1 return other[j] } return 0",
                "if i <= s.len { mut j = i - 1 j = d return s[j] } return 0",
                "if i <= s.len { mut j = i - 1 j += 1 return s[j] } return 0")
        for backend, target, _ in BACKENDS:
            for bodies, proven in ((dropped, True), (kept, False)):
                for body in bodies:
                    with self.subTest(target=target, body=body):
                        self.assertEqual(elided(backend, target, emitted(target, body)) > 0, proven)

    def test_both_backends_reject_inflated_slack(self):
        original = bounds_facts.copy_facts

        def forged(node, proven, blocked=()):
            return frozenset((relation, key, slack if isinstance(relation, tuple) else slack + 1)
                             for relation, key, slack in original(node, proven, blocked))

        for backend, target, rules in BACKENDS:
            for body in (PREVIOUS, NEXT):
                with self.subTest(target=target, body=body), patch.object(rules, "copy_facts", forged), \
                        self.assertRaisesRegex(IRInvariantError, REJECTED):
                    elided(backend, target, emitted(target, body))

    def cases(self, bodies, data):
        return {name: f"\nfn f(data: {data}, start: usize) -> u8 {{ {body} }}\n" for name, body in bodies.items()}

    def test_direct_wasm_traps_match_the_interpreter(self):
        check = direct_cases.IndexProofAliasingTests.check
        check(self, self.cases(SLICE_CASES, "[]u8"), direct_cases.EXPORT,
              ('previous', 'past_previous', 'past_next', 'moved_after'))
        check(self, self.cases(ARRAY_CASES, "[6]u8"), direct_cases.ARRAY_EXPORT, tuple(ARRAY_CASES))

    @unittest.skipUnless(shutil.which('clang'), 'Clang is required')
    def test_native_traps_match_the_interpreter(self):
        check = native_cases.NativeIndexProofAliasingTests.check
        check(self, self.cases(SLICE_CASES, "[]u8"), direct_cases.EXPORT)
        check(self, self.cases(ARRAY_CASES, "[6]u8"), direct_cases.ARRAY_EXPORT)


if __name__ == '__main__':
    unittest.main()
