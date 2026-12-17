"""Contract checks for the runtime's fresh identity token primitive."""
import tempfile
import unittest
from pathlib import Path

import ctypes

from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter


class IdentityTokenTests(unittest.TestCase):
    def test_interpreter_and_native_exports_share_monotonic_counter(self):
        source = '''
export extern "C" fn first()->u64 { return identity_token() }
export extern "C" fn second()->u64 { return identity_token() }
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            program = path / 'tokens.crk'
            program.write_text(source)
            ir = checked(program)
            vm = Interpreter(ir)
            self.assertEqual([vm.invoke(ir.functions[ir.exports[name]]) for name in
                              ('first', 'second', 'first')], [1, 2, 3])
            _, manifest = build(ir, path / 'native', target='native')
            native = ctypes.CDLL(str(path / 'native' / 'module.so'))
            f = getattr(native, manifest['first']['symbol'])
            g = getattr(native, manifest['second']['symbol'])
            f.restype = g.restype = ctypes.c_uint64
            self.assertEqual((f(), g(), f()), (1, 2, 3))

    def test_direct_wasm_scalar_exports_share_monotonic_counter(self):
        source = '''
export extern "C" fn token()->u64 { return identity_token() }
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            program = path / 'tokens.crk'
            program.write_text(source)
            ir = checked(program)
            out = path / 'direct'
            build_direct(ir, out)
            from test_direct_wasm import DirectWasmTests
            harness = DirectWasmTests()
            self.assertEqual(harness.execute(out,
                [('token', []), ('token', []), ('token', [])]),
                [{'value': '1'}, {'value': '2'}, {'value': '3'}])

    def test_separately_compiled_modules_share_c_runtime_counter(self):
        sources = {
            'left': 'export extern "C" fn left()->u64 { return identity_token() }\n',
            'right': 'export extern "C" fn right()->u64 { return identity_token() }\n',
            'main': '''import left.{left}
import right.{right}
export extern "C" fn from_left()->u64 { return left() }
export extern "C" fn from_right()->u64 { return right() }
fn main() {}
''',
        }
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            for name, source in sources.items():
                (path / (name + '.crk')).write_text(source)
            _, checker, diagnostics, _ = compile_path(path / 'main.crk')
            self.assertEqual(diagnostics, [])
            ir = lower(checker)
            _, manifest = build(ir, path / 'native', target='native')
            library = ctypes.CDLL(str(path / 'native' / 'module.so'))
            calls = [getattr(library, manifest[name]['symbol']) for name in
                     ('from_left', 'from_right')]
            for call in calls:
                call.restype = ctypes.c_uint64
            self.assertEqual((calls[0](), calls[1](), calls[0]()), (1, 2, 3))

    def test_counter_exhaustion_traps_before_wrapping(self):
        with tempfile.TemporaryDirectory() as temp:
            program = Path(temp) / 'tokens.crk'
            program.write_text('export extern "C" fn token()->u64 { return identity_token() }\nfn main() {}\n')
            ir = checked(program)
            vm = Interpreter(ir)
            vm.identity_counter = (1 << 64) - 1
            with self.assertRaises(Fault) as caught:
                vm.invoke(ir.functions[ir.exports['token']])
            self.assertEqual(caught.exception.diagnostic.code, 'R009')
            self.assertEqual(vm.identity_counter, (1 << 64) - 1)
