import unittest
from unittest.mock import patch

import frontend
import ir as lowering
from frontend import Fault, compile_source, reject_foreign_features
from ir import LoweredNativeEvidence, lower, lower_with_native_evidence
from uni import evaluate

PLAIN = ('fn leaf(x:i32)->i32 { return x+1 }\n'
         'fn main()->i32 { return leaf(1)-2 }\n'
         'test "one" { assert(leaf(1) == 2) }\n'
         'test "two" { assert(leaf(2) == 3) }\n')
UNSAFE = 'fn other()->i32 { unsafe { return 1 } }\nfn main()->i32 { return other() }\n'


def checked(source):
    _, _, checker, diagnostics = compile_source(source)
    assert not diagnostics, diagnostics
    return checker


def e212(action):
    try:
        action()
    except Fault as error:
        d = error.diagnostic
        return d.code, d.message, d.token.line, d.token.col, d.token.start, d.token.end
    return None


class NativeScanOnceTests(unittest.TestCase):
    def counted(self, source, action):
        calls = []
        original = frontend.native_only_feature_token
        def counting(program):
            calls.append(program)
            return original(program)
        with patch.object(frontend, 'native_only_feature_token', counting), \
                patch.object(lowering, 'native_only_feature_token', counting):
            result = evaluate(source, action)
        return result, calls

    def test_check_run_and_tests_walk_the_program_once(self):
        for action in ('check', 'run', 'test'):
            result, calls = self.counted(PLAIN, action)
            self.assertTrue(result['ok'], result)
            self.assertEqual(len(calls), 1, action)
            self.assertIsInstance(calls[0], frontend.Node)

    def test_native_source_keeps_the_lowering_token_and_diagnostic(self):
        typed, evidence = lower_with_native_evidence(checked(UNSAFE))
        self.assertIsNone(evidence)
        expected = e212(lambda: reject_foreign_features(typed, 'interpreter'))
        self.assertEqual(expected[0], 'E212')
        result, calls = self.counted(UNSAFE, 'check')
        self.assertFalse(result['ok'])
        self.assertEqual(len(result['diagnostics']), 1)
        self.assertIn('E212', result['diagnostics'][0])
        self.assertIn('interpreter is unsupported', result['diagnostics'][0])
        self.assertEqual(len(calls), 2)  # The positive token is memoized on the IR.

    def test_function_mutation_after_lowering_forces_a_rescan(self):
        native = lower(checked(UNSAFE)).functions['other']
        for mutate in ('add', 'replace'):
            typed, evidence = lower_with_native_evidence(checked(PLAIN))
            self.assertIsNone(reject_foreign_features(typed, 'interpreter', evidence))
            if mutate == 'add':
                typed.functions['other'] = native
            else:
                typed.functions['leaf'] = native
            self.assertFalse(evidence.certifies(typed))
            unchecked = e212(lambda: reject_foreign_features(typed, 'interpreter'))
            self.assertEqual(unchecked[0], 'E212')
            self.assertEqual(e212(lambda: reject_foreign_features(typed, 'interpreter', evidence)), unchecked)

    def test_evidence_certifies_only_its_own_program(self):
        _, evidence = lower_with_native_evidence(checked(PLAIN))
        other = lower(checked(UNSAFE))
        other.source_native_only_token = None
        self.assertFalse(evidence.certifies(other))
        self.assertEqual(e212(lambda: reject_foreign_features(other, 'interpreter', evidence)),
                         e212(lambda: reject_foreign_features(other, 'interpreter')))

    def test_later_declarations_are_still_reported(self):
        typed, evidence = lower_with_native_evidence(checked(PLAIN))
        declaration = lower(checked('extern "C" fn external(x:i32)->i32;\nfn main()->i32 { return 0 }\n'))
        typed.foreign_functions.update(declaration.foreign_functions)
        self.assertTrue(evidence.certifies(typed))
        self.assertEqual(e212(lambda: reject_foreign_features(typed, 'interpreter', evidence)),
                         e212(lambda: reject_foreign_features(typed, 'interpreter')))

    def test_lowered_ir_has_no_evidence_absent_from_its_source(self):
        from pathlib import Path
        from modules import compile_path
        root = Path(__file__).resolve().parent.parent
        lowered = 0
        for path in sorted((root / 'examples').glob('*.uni')):
            try:
                _, checker, diagnostics, _ = compile_path(path)
                if diagnostics:
                    continue
                typed, evidence = lower_with_native_evidence(checker)
            except Fault:
                continue
            lowered += 1
            if evidence is not None:
                self.assertIsNone(frontend.native_only_feature_token(typed), path)
        self.assertGreater(lowered, 20)

    def test_allocator_authorities_cannot_reach_ir_through_type_arguments(self):
        source = ('fn g(comptime T:Type)->i32 { return 0 }\n'
                  'fn main()->i32 { return g(NativeAllocator) }\n')
        _, _, _, diagnostics = compile_source(source)
        self.assertIn('E172', [d.code for d in diagnostics])

    def test_evidence_cannot_be_forged(self):
        typed = lower(checked(PLAIN))
        with self.assertRaises(TypeError):
            LoweredNativeEvidence(typed, _token=object())
        with self.assertRaises(TypeError):
            reject_foreign_features(typed, 'interpreter', object())


if __name__ == '__main__':
    unittest.main()
