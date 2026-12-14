"""Regressions for stable call signatures captured by the IR lowerer."""
from dataclasses import FrozenInstanceError
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir import ir as ir_module
from crank_lang.ir.ir import Lowerer, _lower_owned_fresh, lower


class OwnedLoweringTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], [diagnostic.message for diagnostic in diagnostics])
        return checker

    def test_signature_table_is_detached_and_entries_are_immutable(self):
        checker = self.checked('''
            fn forward(comptime T:Type, value:T)->T { return recurse(T,value,0) }
            fn recurse(comptime T:Type, value:T, depth:usize)->T {
                if depth == 0 { return value }
                return recurse(T,value,depth-1)
            }
            fn main()->i32 { return forward(i32,7) }
        ''')
        lowerer = Lowerer(checker)
        signatures = lowerer.function_signatures
        signature = signatures['forward']
        self.assertEqual(tuple(parameter.value for parameter in signature.params), ('T', 'value'))
        self.assertEqual(tuple(parameter.comptime for parameter in signature.params), (True, False))
        self.assertTrue(signature.params[0].type.name == 'Type')
        with self.assertRaises(FrozenInstanceError):
            signature.foreign = True
        with self.assertRaises(FrozenInstanceError):
            signature.params[0].type = signature.params[1].type

        checker.functions['forward'].attrs['params'][0].attrs['type'] = None
        checker.functions['forward'].attrs['params'].reverse()
        self.assertEqual(tuple(parameter.value for parameter in signatures['forward'].params), ('T', 'value'))
        self.assertEqual(tuple(parameter.comptime for parameter in signatures['forward'].params), (True, False))
        self.assertTrue(signatures['forward'].params[0].type.name == 'Type')

    def test_forward_recursive_and_multiple_generic_instances_keep_ir_and_c_order(self):
        from crank_lang.backends.c.backend import CBackend
        from tools.bench.benchmark_semantic_session import canonical_ir_sha256

        source = '''
            fn main()->i32 {
                let first = forward(i32,7,2)
                let second = forward(i32,5,1)
                return first + second
            }
            fn forward(comptime T:Type, value:T, depth:usize)->T {
                return recurse(T,value,depth)
            }
            fn recurse(comptime T:Type, value:T, depth:usize)->T {
                if depth == 0 { return value }
                return recurse(T,value,depth-1)
            }
            fn use_bool()->bool { return forward(bool,true,1) }
        '''

        def result():
            checker = self.checked(source)
            ir = lower(checker)
            backend = CBackend(ir)
            generated, manifest = backend.generate()
            return (ir, (canonical_ir_sha256(ir), ir.dump(), generated, manifest,
                         backend.native_header, tuple(backend.native_modules.items()),
                         backend.native_entry))

        first_ir, first = result()
        second_ir, second = result()
        self.assertEqual(first, second)
        forward_instances = [name for name in first_ir.functions if name.startswith('forward__ct_')]
        recurse_instances = [name for name in first_ir.functions if name.startswith('recurse__ct_')]
        self.assertEqual(len(forward_instances), 2)
        self.assertEqual(len(recurse_instances), 2)
        for name in recurse_instances:
            recursive_call = first_ir.functions[name].children[-1].children[0]
            self.assertEqual(first_ir.call_parts(recursive_call)[0], name)

    def test_constraint_failure_keeps_original_diagnostic(self):
        _, _, _, diagnostics = compile_source('''
            fn bounded(comptime N:usize, value:i32)->i32 where N<=8 { return value }
            fn main()->i32 { return bounded(9,1) }
        ''')
        self.assertTrue(diagnostics)
        self.assertEqual(diagnostics[0].code, 'E182')
        self.assertEqual(diagnostics[0].token.text, '(')

    def test_default_and_owned_paths_match_module_ir_and_c_bundle(self):
        from crank_lang.backends.c.backend import CBackend
        from tools.bench.benchmark_semantic_session import canonical_ir_sha256
        from crank_lang.frontend.modules import compile_path

        helpers = '''
            export fn increment(value:i32)->i32 { return value + 1 }
            export fn identity(comptime T:Type, value:T)->T { return value }
        '''
        main = '''
            import helpers.{increment,identity}
            import "base:mem"
            type Pair { first:i32, second:i32 }
            fn main()->i32 {
                let ready = identity(bool,true)
                if ready {
                    return increment(scalar(identity(i32,4)))
                        + recursive(3,2) + record_local()
                        + ((owner_path() catch 0) as i32)
                }
                return 0
            }
            fn scalar(value:i32)->i32 { return identity(i32,value) }
            fn recursive(value:i32, depth:usize)->i32 {
                if depth == 0 { return value }
                return recursive(value,depth-1)
            }
            fn record_local()->i32 {
                let pair = Pair {first:1,second:2}
                let Pair {first:a,second:b} = pair
                return a + b
            }
            fn borrowed(data:ref Buffer(u8))->usize { return data.len }
            fn owner_path()->Error!usize {
                mut heap = system_allocator()
                mut data = try buffer(u8,mut heap,2)
                return borrowed(ref data)
            }
            error Error { include mem.Error }
        '''

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'helpers.crk').write_text(helpers)
            path = root / 'main.crk'
            path.write_text(main)

            def compile_owned(owned):
                program, checker, diagnostics, sources = compile_path(path)
                self.assertEqual(diagnostics, [], [item.message for item in diagnostics])
                self.assertIs(program, checker.program)
                first = program.children[0]
                self.assertIs(program.token, first.token)
                ir = _lower_owned_fresh(checker) if owned else lower(checker)
                backend = CBackend(ir)
                generated, manifest = backend.generate()
                bundle = (canonical_ir_sha256(ir), ir.dump(), generated, manifest,
                          backend.native_header, tuple(backend.native_modules.items()),
                          backend.native_entry)
                self.assertEqual(ir.source_inputs, sources)
                return checker, ir, bundle, first.value

            clone_checker, clone_ir, clone_bundle, first_name = compile_owned(False)
            owned_checker, owned_ir, owned_bundle, owned_first_name = compile_owned(True)
            self.assertEqual(first_name, owned_first_name)
            self.assertEqual(clone_bundle, owned_bundle)
            # The first declaration token is shared with the program root in
            # ModuleLoader output, so that function must stay on the clone path.
            self.assertIs(clone_ir.program.token, clone_checker.functions[first_name].token)
            self.assertIs(owned_ir.program.token, owned_checker.functions[owned_first_name].token)
            self.assertIsNot(owned_ir.functions['scalar'], clone_checker.functions['scalar'])
            self.assertIs(owned_ir.functions['scalar'], owned_checker.functions['scalar'])
            self.assertIs(owned_ir.functions['recursive'], owned_checker.functions['recursive'])
            self.assertIs(owned_ir.functions['record_local'], owned_checker.functions['record_local'])
            self.assertIsNot(owned_ir.functions[first_name], owned_checker.functions[first_name])

            recurse = owned_ir.functions['recursive'].children[-1].children[0]
            self.assertEqual(owned_ir.call_parts(recurse)[0], 'recursive')
            for name in ('scalar', 'recursive', 'record_local', 'main'):
                self.assertIsNot(owned_ir.functions[name], clone_ir.functions[name])

    def test_owned_path_reduces_actual_function_root_deepcopy_calls(self):
        from crank_lang.frontend.modules import compile_path

        source = '''
            fn main()->i32 { return scalar(7) + recursive(3,2) }
            fn scalar(value:i32)->i32 { return value }
            fn recursive(value:i32, depth:usize)->i32 {
                if depth == 0 { return value }
                return recursive(value,depth-1)
            }
            fn generic(comptime T:Type, value:T)->T { return value }
        '''

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            path.write_text(source)

            def count_function_root_copies(owned):
                _, checker, diagnostics, _ = compile_path(path)
                self.assertEqual(diagnostics, [])
                function_ids = {id(function) for function in checker.functions.values()}
                original_deepcopy = copy.deepcopy
                copied_roots = []

                def observe(value, *args, **kwargs):
                    if id(value) in function_ids:
                        copied_roots.append(id(value))
                    return original_deepcopy(value, *args, **kwargs)

                with patch('copy.deepcopy', side_effect=observe), \
                        patch.object(ir_module, 'clone_ast', side_effect=observe):
                    result = _lower_owned_fresh(checker) if owned else lower(checker)
                return result, copied_roots, checker

            clone_ir, clone_roots, _ = count_function_root_copies(False)
            owned_ir, owned_roots, owned_checker = count_function_root_copies(True)
            self.assertEqual(clone_ir.dump(), owned_ir.dump())
            self.assertLess(len(owned_roots), len(clone_roots))
            self.assertIn(id(owned_checker.functions['main']), owned_roots)
            self.assertIsNot(owned_ir.functions['main'], owned_checker.functions['main'])
            self.assertNotIn(id(owned_checker.functions['scalar']), owned_roots)
            self.assertNotIn(id(owned_checker.functions['recursive']), owned_roots)
            self.assertIs(owned_ir.functions['scalar'], owned_checker.functions['scalar'])
            self.assertIs(owned_ir.functions['recursive'], owned_checker.functions['recursive'])

    def test_default_lowering_keeps_builder_independent_and_reusable(self):
        source = '''
            fn main()->i32 { return scalar(7) }
            fn scalar(value:i32)->i32 { return value }
        '''
        checker = self.checked(source)
        original = checker.program.dump()
        first = lower(checker)
        first_dump = first.dump()
        first.functions['scalar'].attrs['test_mutation'] = [1]
        second = lower(checker)
        self.assertEqual(checker.program.dump(), original)
        self.assertEqual(second.dump(), first_dump)

    def test_owned_scalar_error_returns_avoid_copy_with_exact_output_parity(self):
        from crank_lang.backends.c.backend import CBackend
        from tools.bench.benchmark_semantic_session import canonical_ir_sha256
        from crank_lang.interpreter.runtime import Interpreter

        source = '''
            error Error { Negative = "negative" }
            fn main()->i32 { return checked(7) catch 99 }
            fn checked(value:i32)->Error!i32 {
                if value < 0 { fail Error.Negative }
                return try recursive(value,2)
            }
            fn recursive(value:i32, depth:usize)->Error!i32 {
                if depth == 0 { return value }
                return try recursive(value,depth-1)
            }
            fn rejected()->i32 { return checked(-1) catch 99 }
        '''
        bundles = []
        for consume in (False, True):
            checker = self.checked(source)
            originals = dict(checker.functions)
            ids = {id(fn) for fn in originals.values()}
            copied = []
            deepcopy = copy.deepcopy

            def observe(value, *args, **kwargs):
                if id(value) in ids:
                    copied.append(id(value))
                return deepcopy(value, *args, **kwargs)

            with patch('copy.deepcopy', side_effect=observe), \
                    patch.object(ir_module, 'clone_ast', side_effect=observe):
                result = _lower_owned_fresh(checker) if consume else lower(checker)
            bundles.append((canonical_ir_sha256(result), CBackend(result).generate()))
            self.assertEqual(Interpreter(result).run('main'), 7)
            self.assertEqual(Interpreter(result).run('rejected'), 99)
            for name in ('checked', 'recursive'):
                self.assertEqual(id(originals[name]) in copied, not consume)
                self.assertEqual(result.functions[name] is originals[name], consume)
            if not consume:
                before = result.dump()
                originals['checked'].attrs['test_mutation'] = [1]
                self.assertEqual(result.dump(), before)
        self.assertEqual(*bundles)

    def test_owned_transfer_gate_ignores_signature_types_and_retains_fallbacks(self):
        from dataclasses import replace
        from crank_lang.frontend.frontend import Ty

        checker = self.checked('''
            fn main()->i32 { return checked(1) catch 0 }
            fn checked(value:i32)->Error!i32 { return value }
            error Error { Failed }
        ''')
        lowerer = Lowerer(checker)
        lowerer._transfer_owned_functions = True
        fn = checker.functions['checked']
        signature = lowerer.function_signatures['checked']
        self.assertTrue(lowerer._can_transfer_owned_function(fn, signature, {}))
        # Ownership of the declaration graph does not depend on its types.
        for payload in (Ty('void'), Ty('buffer', Ty('u8')),
                        Ty('slice', Ty('u8')), Ty('ref', Ty('i32')),
                        Ty('error', Ty('i32')), Ty('Pair')):
            for result in (payload, Ty('error', payload)):
                with self.subTest(result=result):
                    changed = replace(signature, return_type=result)
                    self.assertTrue(lowerer._can_transfer_owned_function(fn, changed, {}))
        self.assertFalse(lowerer._can_transfer_owned_function(fn, signature, {'T': Ty('i32')}))
        self.assertFalse(Lowerer(checker)._can_transfer_owned_function(fn, signature, {}))
        self.assertFalse(lowerer._can_transfer_owned_function(
            fn, replace(signature, foreign=True), {}))
        for attribute, value in (('constraints', [1]), ('using', [])):
            with self.subTest(attribute=attribute):
                fn.attrs[attribute] = value
                self.assertFalse(lowerer._can_transfer_owned_function(fn, signature, {}))
                fn.attrs.pop(attribute)
        for attribute in ('mutable', 'readonly'):
            fn.attrs['params'][0].attrs[attribute] = True
            self.assertTrue(lowerer._can_transfer_owned_function(fn, signature, {}))
            fn.attrs['params'][0].attrs.pop(attribute)
        comptime = replace(signature, params=(
            replace(signature.params[0], comptime=True),))
        self.assertFalse(lowerer._can_transfer_owned_function(fn, comptime, {}))
        root = checker.functions['main']
        self.assertIs(root.token, checker.program.token)
        self.assertFalse(lowerer._can_transfer_owned_function(
            root, lowerer.function_signatures['main'], {}))
        lowerer.ir.source_native_only_token = fn.token
        self.assertFalse(lowerer._can_transfer_owned_function(fn, signature, {}))

    def test_owned_checker_is_one_shot_after_success_and_failure(self):
        source = 'fn main()->i32 { return scalar(7) } fn scalar(value:i32)->i32 { return value }'
        checker = self.checked(source)
        _lower_owned_fresh(checker)
        with self.assertRaises(RuntimeError):
            _lower_owned_fresh(checker)
        with self.assertRaises(RuntimeError):
            lower(checker)

        failing = '''
            fn modulo(comptime T:Type, left:T, right:T)->T { return left % right }
            fn main()->i32 { let ignored = modulo(f64,3.0,2.0) return 0 }
        '''
        clone_failed_checker = self.checked(failing)
        with self.assertRaises(Fault) as clone_error:
            lower(clone_failed_checker)
        failed_checker = self.checked(failing)
        with self.assertRaises(Fault) as owned_error:
            _lower_owned_fresh(failed_checker)
        self.assertEqual(owned_error.exception.diagnostic.code, clone_error.exception.diagnostic.code)
        self.assertEqual(owned_error.exception.diagnostic.message, clone_error.exception.diagnostic.message)
        self.assertEqual(owned_error.exception.diagnostic.token.text, clone_error.exception.diagnostic.token.text)
        with self.assertRaises(RuntimeError):
            _lower_owned_fresh(failed_checker)
        with self.assertRaises(RuntimeError):
            lower(failed_checker)

    def test_native_only_source_disables_transfer_but_still_consumes_checker(self):
        from tools.bench.benchmark_semantic_session import canonical_ir_sha256
        from crank_lang.frontend.frontend import native_only_feature_token

        source = '''
            fn main()->i32 { return helper(7) }
            fn helper(value:i32)->i32 { return value }
            fn native(a:mut NativeAllocator)->i32 { return 1 }
        '''
        clone_checker = self.checked(source)
        owned_checker = self.checked(source)
        clone = lower(clone_checker)
        token = native_only_feature_token(owned_checker.program)
        owned = _lower_owned_fresh(owned_checker)
        self.assertEqual(canonical_ir_sha256(clone), canonical_ir_sha256(owned))
        self.assertIs(owned.source_native_only_token, token)
        self.assertIsNot(owned.functions['helper'], owned_checker.functions['helper'])
        with self.assertRaises(RuntimeError):
            lower(owned_checker)


if __name__ == '__main__':
    unittest.main()
