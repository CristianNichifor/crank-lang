import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.ir import ir as lowering
from crank_lang.frontend.frontend import Fault, compile_source, reject_foreign_features
from crank_lang.ir.ir import LoweredNativeEvidence, lower, lower_with_native_evidence
from crank import evaluate

PLAIN = ('fn leaf(x:i32)->i32 { return x+1 }\n'
         'fn main()->i32 { return leaf(1)-2 }\n'
         'test "one" { assert(leaf(1) == 2) }\n'
         'test "two" { assert(leaf(2) == 3) }\n')
UNSAFE = 'fn other(a:mut NativeAllocator)->i32 { return 1 }\nfn main()->i32 { return 1 }\n'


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
        from crank_lang.frontend.modules import compile_path
        root = Path(__file__).resolve().parent.parent
        lowered = 0
        for path in sorted((root / 'examples').glob('*.crk')):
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

    def test_walk_finds_the_same_first_evidence_as_the_reference(self):
        from crank_lang.frontend.frontend import Ty, _mentions_native_allocator, native_only_feature_token

        def reference(program):
            pending = list(program.functions.values() if hasattr(program, 'functions') else [program])
            while pending:
                node = pending.pop()
                attrs = node.attrs
                for key in ('type', 'resolved', 'return'):
                    ty = attrs.get(key)
                    if isinstance(ty, Ty) and (ty.name == 'NativeAllocator' or (
                            (ty.elem is not None or ty.args) and _mentions_native_allocator(ty))):
                        return node.token
                if attrs.get('foreign'): return node.token
                pending.extend(node.children)
                for key in ('body', 'else', 'arms', 'params'): pending.extend(attrs.get(key, ()))
            return None

        pieces = ('fn hidden(comptime T:Type,x:T,a:mut NativeAllocator)->T { return x }\n',
                  'extern "C" fn external(x:i32)->i32;\n',
                  'fn take(a:mut NativeAllocator)->i32 { return 0 }\n',
                  'fn branch(x:i32)->i32 { if x > 0 { unsafe { return 1 } } else { return 2 } }\n')
        seen = set()
        for first in range(len(pieces)):
            for second in range(len(pieces)):
                if first == second:
                    continue
                source = pieces[first] + pieces[second] + PLAIN
                program, _, checker, diagnostics = compile_source(source)
                self.assertFalse(diagnostics, source)
                typed = lower(checked(source))
                typed.source_native_only_token = None
                typed.foreign_functions = {}
                for root in (program, checker.program, typed):
                    token = native_only_feature_token(root)
                    self.assertIs(token, reference(root), source)
                    if token is not None:
                        seen.add((token.line, token.col))
        self.assertGreater(len(seen), 3)
        for root in (checked(PLAIN).program, lower(checked(PLAIN))):
            self.assertIsNone(native_only_feature_token(root))

    def test_evidence_cannot_be_forged(self):
        typed = lower(checked(PLAIN))
        with self.assertRaises(TypeError):
            LoweredNativeEvidence(typed, _token=object())
        with self.assertRaises(TypeError):
            reject_foreign_features(typed, 'interpreter', object())


if __name__ == '__main__':
    unittest.main()
