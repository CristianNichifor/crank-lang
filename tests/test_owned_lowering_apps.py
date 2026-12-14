"""Whole-application parity for the private consuming lowerer; no timings."""
from pathlib import Path
import unittest

from crank_lang.backends.c.backend import CBackend
from tools.bench.benchmark_semantic_session import canonical_ir_sha256
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir.ir import _lower_owned_fresh, lower
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter


ROOT = Path(__file__).resolve().parents[1]


class OwnedLoweringApplicationTests(unittest.TestCase):
    def test_scalar_signature_with_owned_error_union_local(self):
        # A scalar signature does not imply a body without owners. Even an
        # uninspected allocation result owns its successful Buffer payload.
        source = '''
            fn main()->i32 { return owner_local() }
            fn owner_local()->i32 {
                mut heap = system_allocator()
                let pending = buffer(u8,mut heap,2)
                let moved = move pending
                return 7
            }
        '''
        results = []
        for consume in (False, True):
            _, _, checker, diagnostics = compile_source(source)
            self.assertEqual(diagnostics, [])
            original = checker.functions['owner_local']
            ir = _lower_owned_fresh(checker) if consume else lower(checker)
            self.assertEqual(ir.functions['owner_local'] is original, consume)
            results.append((canonical_ir_sha256(ir), CBackend(ir).generate(),
                            DirectWasmBackend(ir).generate()))
            vm = Interpreter(ir)
            self.assertEqual(vm.run('main'), 7)
            self.assertEqual(vm.live, 0)
        self.assertEqual(results[0], results[1])

    def test_aggregate_and_borrowed_signatures_transfer_with_exact_parity(self):
        source = '''import "base:mem"

error Error { include mem.Error }

            type Pair { first:i32, second:i32 }
            enum Outcome { Empty, Scalar(i32), Owned(Buffer(u8)) }
            fn main()->i32 { return run() catch 99 }
            fn run()->Error!i32 {
                mut heap = system_allocator()
                mut pair = make(3)
                bump(mut pair)
                mut data = try buffer(u8,mut heap,2)
                data[0] = 4
                let total = sum(ref pair) + (measure(ref data) as i32)
                return total + weigh(wrap(move data)) + weigh(pick(total))
            }
            fn make(value:i32)->Pair { return Pair {first:value,second:value+1} }
            fn bump(pair:mut Pair) { pair.first = pair.first + 1 }
            fn sum(pair:ref Pair)->i32 { return pair.first + pair.second }
            fn measure(data:ref Buffer(u8))->usize { return data.len }
            fn wrap(data:Buffer(u8))->Outcome { return Outcome.Owned(move data) }
            fn pick(value:i32)->Outcome {
                if value == 0 { return Outcome.Empty }
                return Outcome.Scalar(value)
            }
            fn weigh(outcome:Outcome)->i32 {
                match move outcome {
                    Outcome.Empty { return 1 }
                    Outcome.Scalar(value) { return value }
                    Outcome.Owned(data) { return data.len as i32 }
                }
            }
        '''
        transferred = ('run', 'make', 'bump', 'sum', 'measure', 'wrap', 'pick', 'weigh')
        results = []
        for consume in (False, True):
            _, _, checker, diagnostics = compile_source(source)
            self.assertEqual(diagnostics, [], [item.message for item in diagnostics])
            originals = dict(checker.functions)
            ir = _lower_owned_fresh(checker) if consume else lower(checker)
            for name in transferred:
                self.assertEqual(ir.functions[name] is originals[name], consume, name)
            results.append((canonical_ir_sha256(ir), CBackend(ir).generate(),
                            DirectWasmBackend(ir).generate()))
            vm = Interpreter(ir)
            results.append(vm.run('main'))
            self.assertEqual(vm.live, 0)
        self.assertEqual(results[:2], results[2:])

    def test_declarations_share_no_mutable_state_except_the_root_token(self):
        # Transfer hands a declaration graph to the IR without copying it, so
        # nothing mutable in it may be reachable from another declaration.
        from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty

        def reachable(root):
            seen, pending = {}, [root]
            while pending:
                value = pending.pop()
                kind = type(value)
                if kind in (str, int, float, bool, bytes, type(None), Ty, frozenset, StaticTable):
                    continue
                if id(value) in seen:
                    continue
                seen[id(value)] = value
                if kind is Node:
                    pending.extend((value.token, value.value, value.children, value.attrs))
                elif kind is dict:
                    pending.extend(value.values())
                elif kind in (list, tuple, set):
                    pending.extend(value)
                elif kind is not Token:
                    pending.extend(vars(value).values())
            return seen

        def immutable(value):
            return type(value) is tuple and all(type(item) in (str, int) or immutable(item) for item in value)

        for relative in ('benchmarks/edit-reuse/workload/main.crk',
                         'examples/compiler-workload/main.crk'):
            with self.subTest(application=relative):
                program, checker, diagnostics, _ = compile_path(ROOT / relative)
                self.assertEqual(diagnostics, [])
                functions = {id(function) for function in checker.functions.values()}
                self.assertGreater(len(functions), 50)
                owners = {}
                for declaration in {id(node): node for node in (
                        *program.children, *checker.functions.values(),
                        *checker.records.values(), *checker.contexts.values())}.values():
                    for identity, value in reachable(declaration).items():
                        owners.setdefault(identity, (value, set()))[1].add(id(declaration))
                shared = [value for value, declarations in owners.values()
                          if len(declarations) > 1 and declarations & functions
                          # A tuple of names or numbers is immutable, so sharing it is harmless.
                          and not immutable(value)]
                self.assertTrue(all(value is program.token for value in shared), shared[:3])

    def test_application_ir_and_both_emitter_outputs_match(self):
        for relative in (
            'benchmarks/edit-reuse/workload/main.crk',
            'examples/compiler-workload/main.crk',
            'examples/config-arena-report.crk',
            'examples/borrowed-lookup.crk',
        ):
            with self.subTest(application=relative):
                bundles = []
                for consume in (False, True):
                    _, checker, diagnostics, sources = compile_path(ROOT / relative)
                    self.assertEqual(diagnostics, [])
                    ir = _lower_owned_fresh(checker) if consume else lower(checker)
                    self.assertEqual(ir.source_inputs, sources)
                    # Check graph aliases before either backend can annotate IR.
                    fingerprint = canonical_ir_sha256(ir)
                    c = CBackend(ir)
                    generated, manifest = c.generate()
                    wasm, wasm_manifest = DirectWasmBackend(ir).generate()
                    bundles.append((fingerprint, generated, manifest,
                                    c.native_header, tuple(c.native_modules.items()),
                                    c.native_entry, wasm, wasm_manifest))
                self.assertEqual(bundles[0], bundles[1])


if __name__ == '__main__':
    unittest.main()
