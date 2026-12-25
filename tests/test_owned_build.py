"""The CLI build consumes its private parse through owned expansion and lowering."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import generic_data
from crank_lang.ir import ir
from crank_lang.backends.c.backend import CBackend
from tools.bench.benchmark_semantic_session import canonical_ir_sha256
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.modules import _compile_path_owned, compile_path

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ('examples/generic-data.crk', 'examples/generic-functions.crk',
          'selfhost/parser-driver.crk', 'examples/compiler-workload/main.crk',
          'examples/owning-rows.crk', 'examples/direct-aggregates.crk')
SOURCE = ('type Box(comptime T:Type){value:T}\n'
          'fn first(x:Box(i32))->i32{return x.value}\n'
          'fn twice(x:i32)->i32{return x+x}\n'
          'fn identity(comptime T:Type,x:T)->T{return x}\n'
          'fn main(){ print(twice(identity(i32,first(Box(i32){value:2})))) }\n')


def c_output(backend):
    generated, manifest = backend.generate()
    return (canonical_ir_sha256(backend.ir), generated, manifest, backend.native_header,
            tuple(backend.native_modules.items()), backend.native_entry)


class OwnedBuildTests(unittest.TestCase):
    def owned_checker(self, path):
        checker, diagnostics, _ = _compile_path_owned(path)
        self.assertEqual(diagnostics, [])
        return checker

    def test_owned_build_artifacts_match_public_lowering(self):
        for path in CORPUS:
            with self.subTest(path=path):
                _, checker, diagnostics, _ = compile_path(ROOT / path, reached_only=True)
                self.assertEqual(diagnostics, [])
                public_c = c_output(CBackend(checker))
                owned_c = c_output(CBackend(self.owned_checker(ROOT / path), _owned_lowering=True))
                self.assertEqual(public_c, owned_c)
                try:
                    public_wasm = DirectWasmBackend(checker).generate()
                except Exception as error:
                    public_wasm = repr(error)
                try:
                    owned_wasm = DirectWasmBackend(self.owned_checker(ROOT / path),
                                                   _owned_lowering=True).generate()
                except Exception as error:
                    owned_wasm = repr(error)
                self.assertEqual(public_wasm, owned_wasm)

    def test_a_check_consumes_its_trees_and_answers_as_public_lowering(self):
        import crank
        lowered, real = [], ir._lower_owned_fresh

        def owned(checker, **options):
            lowered.append(checker)
            return real(checker, **options)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            # A program without a fault, a use after a move, which lowering finds, and one of the checker.
            for source, code in ((SOURCE, None), (SOURCE + 'fn use(b:Buffer(u8)){let c=move b let d=move b print(c.len+d.len)}\n', 'E160'),
                                 (SOURCE + 'fn bad()->i32{return missing}\n', 'E101')):
                with self.subTest(code):
                    path.write_text(source)
                    program, checker, diagnostics, _ = compile_path(path)
                    expected = crank.evaluate(source, 'check', str(path), compiled=(program, checker, diagnostics))
                    self.assertEqual([issue['code'] for issue in expected['issues']] or [None], [code])
                    lowered.clear()
                    with patch.object(ir, '_lower_owned_fresh', owned), patch('sys.stdout', new_callable=io.StringIO) as out, \
                            patch('sys.argv', ['crank', 'check', str(path), '--json']):
                        self.assertEqual(crank.main(), 0 if code is None else 1)
                    found = json.loads(out.getvalue())
                    for held in (found, expected): held.pop('milliseconds')
                    self.assertEqual(found, expected)
                    self.assertEqual(len(lowered), 0 if code == 'E101' else 1)

    def test_owned_build_skips_concrete_root_copies_and_consumes_checker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            path.write_text(SOURCE)
            copied = []

            def observe(clone):
                def copy(value):
                    copied.append(getattr(value, 'value', None))
                    return clone(value)
                return copy

            with patch.object(generic_data, 'clone_ast', observe(generic_data.clone_ast)), \
                    patch.object(ir, 'clone_ast', observe(ir.clone_ast)):
                checker = self.owned_checker(path)
                roots = {name: checker.functions[name] for name in ('twice', 'main')}
                backend = CBackend(checker, _owned_lowering=True)
                self.assertNotIn('twice', copied)
                self.assertNotIn('main', copied)
                # A generic root is consumed as well: only its instances are copies.
                self.assertNotIn('identity', copied)
                instances = [fn for name, fn in backend.ir.functions.items() if name.startswith('identity__ct_')]
                self.assertTrue(instances)
                self.assertTrue(all(fn is not checker.functions['identity'] for fn in instances))
                for name, node in roots.items():
                    self.assertIs(backend.ir.functions[name], node)
                with self.assertRaisesRegex(RuntimeError, 'already consumed'):
                    CBackend(checker)

                # Public compilation keeps both copy boundaries.
                copied.clear()
                _, checker, diagnostics, _ = compile_path(path)
                self.assertEqual(diagnostics, [])
                CBackend(checker)
                self.assertEqual(copied.count('twice'), 2)
                CBackend(checker)


if __name__ == '__main__':
    unittest.main()
