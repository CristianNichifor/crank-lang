"""How often unique-owner lowering transfers a function and how often it copies one.

The counts are exact for this source: owned lowering copies one declaration
per generic instance, one per capability function and the one that shares the
program root's token, and transfers every other function without a copy.
"""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import ir as ir_module
from crank_lang.ir.ir import Lowerer, _lower_owned_fresh, lower

SOURCE = '''
    fn main()->i32 {
        with Counter = Counter { count: 1 } { return plain(next()) + same(i32,2) + same(i32,3) + twice(4) }
    }
    context Counter { count: mut i32 }
    fn next()->i32 using Counter {
        context.count += 1
        return context.count
    }
    fn plain(value:i32)->i32 { return recursive(value,2) }
    fn recursive(value:i32, depth:i32)->i32 {
        if depth == 0 { return value }
        return recursive(value,depth-1)
    }
    fn twice(value:i32)->i32 { return same(i32,value) + wide(value) }
    fn wide(value:i32)->i32 { return same(i64,value as i64) as i32 }
    fn same(comptime T:Type, value:T)->T { return value }
'''
PLAIN = ('plain', 'recursive', 'twice', 'wide')


class SerialTransferTests(unittest.TestCase):
    def checked(self):
        _, _, checker, diagnostics = compile_source(SOURCE)
        self.assertEqual(diagnostics, [], [diagnostic.message for diagnostic in diagnostics])
        return checker

    def lowered(self, owned):
        """(checker, its functions before lowering, IR, gate answers, copied declarations)."""
        checker = self.checked()
        before = dict(checker.functions)
        answers, copied = [], []
        gate, clone = Lowerer._can_transfer_owned_function, ir_module.clone_ast

        copy_template = ir_module._copy_template

        def asked(lowerer, fn, signature, mapping):
            answer = gate(lowerer, fn, signature, mapping)
            answers.append((fn.value, bool(mapping), answer))
            return answer

        def cloned(value):
            if any(value is fn for fn in before.values()):
                copied.append(value.value)
            return clone(value)

        def copied_template(value, known_tree):
            result = copy_template(value, known_tree)
            # A declined fast path falls back to clone_ast, counted above.
            if result is not None:
                copied.append(value.value)
            return result

        with patch.object(Lowerer, '_can_transfer_owned_function', asked), \
                patch.object(ir_module, '_copy_template', copied_template), \
                patch.object(ir_module, 'clone_ast', cloned):
            ir = _lower_owned_fresh(checker) if owned else lower(checker)
        return checker, before, ir, answers, copied

    def test_owned_lowering_copies_only_the_functions_it_cannot_own(self):
        _, before, ir, answers, copied = self.lowered(True)
        # One question per lowered function: two instances of `same`, never a third for i32.
        self.assertEqual(len(answers), len(ir.functions))
        self.assertEqual(sorted(name for name, _, answer in answers if answer), sorted(PLAIN))
        self.assertEqual(sorted(copied), ['main', 'next', 'same', 'same'])
        for name in PLAIN:
            self.assertIs(ir.functions[name], before[name])
        # The root token, a capability and a generic body stay with the checker.
        for name in ('main', 'next'):
            self.assertIsNot(ir.functions[name], before[name])
        instances = [name for name in ir.functions if name.startswith('same__ct_')]
        self.assertEqual(len(instances), 2)
        for name in instances:
            self.assertIsNot(ir.functions[name], before['same'])
            self.assertEqual([param.value for param in ir.functions[name].attrs['params']], ['value'])
        self.assertTrue(all(param.attrs['comptime'] for param in before['same'].attrs['params'][:1]))
        self.assertEqual(len(before['same'].attrs['params']), 2)

    def test_cloning_lowering_copies_every_function_once_per_instance(self):
        _, before, ir, answers, copied = self.lowered(False)
        self.assertFalse(any(answer for _, _, answer in answers))
        self.assertEqual(sorted(copied), sorted(['main', 'next', 'same', 'same', *PLAIN]))
        for name in ('main', 'next', *PLAIN):
            self.assertIsNot(ir.functions[name], before[name])

    def test_both_modes_lower_to_the_same_program(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.interpreter.runtime import Interpreter
        from tools.bench.benchmark_semantic_session import canonical_ir_sha256

        results = []
        for owned in (False, True, True):
            _, _, ir, _, _ = self.lowered(owned)
            generated, manifest = CBackend(ir).generate()
            results.append((canonical_ir_sha256(ir), list(ir.functions), generated, manifest,
                            Interpreter(ir).run('main')))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])
        self.assertEqual(results[0][-1], 15)


if __name__ == '__main__':
    unittest.main()
