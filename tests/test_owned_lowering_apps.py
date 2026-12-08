"""Whole-application parity for the private consuming lowerer; no timings."""
from pathlib import Path
import unittest

from backend import CBackend
from benchmark_semantic_session import canonical_ir_sha256
from direct_wasm import DirectWasmBackend
from frontend import compile_source
from ir import _lower_owned_fresh, lower
from modules import compile_path
from runtime import Interpreter


ROOT = Path(__file__).resolve().parents[1]


class OwnedLoweringApplicationTests(unittest.TestCase):
    def test_scalar_signature_with_owned_error_union_local(self):
        # A scalar signature does not imply a body without owners. Even an
        # uninspected allocation result owns its successful Buffer payload.
        source = '''
            fn main()->i32 { return owner_local() }
            fn owner_local()->i32 {
                let pending = buffer(u8,2)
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

    def test_application_ir_and_both_emitter_outputs_match(self):
        for relative in (
            'examples/compiler-workload/main.uni',
            'examples/config-arena-report.uni',
            'examples/borrowed-lookup.uni',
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
