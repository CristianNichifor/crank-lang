"""Atomic-type reuse must not skip substitutions or data resolution."""
import unittest
from crank_lang.frontend.frontend import Ty, compile_source
from crank_lang.ir.ir import Lowerer, lower
from crank_lang.semantics import affine


class SpecializationTypeReuseTests(unittest.TestCase):
    def lowerer(self, source='fn main() {}'):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        worker = Lowerer(checker)
        worker.token = checker.program.token
        return worker

    def test_concrete_atomic_annotations_are_reused(self):
        worker = self.lowerer()
        for name in ('i32','u8','usize','f64','void','Arena','NamedRecord'):
            with self.subTest(name=name):
                ty = Ty(name)
                self.assertIs(worker.subst(ty, {}), ty)
                self.assertIs(worker.subst(ty, {'Unrelated':Ty('u32')}), ty)
        value = Ty('i32')
        attrs = {'resolved':value, 'type':value, 'children':[value]}
        rewritten = worker.subst(attrs,{})
        self.assertIsNot(rewritten,attrs)
        self.assertIsNot(rewritten['children'],attrs['children'])
        self.assertIs(rewritten['resolved'],value)

    def test_mapping_precedes_atomic_reuse_and_nested_lengths_still_resolve(self):
        worker = self.lowerer()
        actual = Ty('buffer',Ty('u8'))
        self.assertIs(worker.subst(Ty('T'), {'T':actual}),actual)
        symbolic = Ty('array',Ty('T'),affine.Affine(1,(('N',1),)))
        self.assertEqual(worker.subst(symbolic, {'T':Ty('i32'),'N':3}),Ty('array',Ty('i32'),4))
        self.assertEqual(symbolic.elem,Ty('T'))

    def test_applied_data_is_resolved_and_generic_ir_is_concrete(self):
        source = '''type Box(comptime T: Type) { value: T }
        fn wrap(comptime T: Type, value:T)->Box(T) { return Box(T){value:value} }
        fn main() { let x=wrap(i32,7) print(x.value) }
        '''
        worker=self.lowerer(source)
        result=lower(worker.checker)
        # Lowering succeeds and no runtime signature contains the type variable.
        for fn in result.functions.values():
            self.assertNotEqual(fn.attrs['return'],Ty('T'))
            for param in fn.attrs['params']:
                self.assertNotEqual(param.attrs['type'],Ty('T'))
        self.assertTrue(any(any(field.attrs.get("type") == Ty("i32") for field in record.children)
                            for record in result.records.values()))


if __name__ == '__main__':
    unittest.main()
