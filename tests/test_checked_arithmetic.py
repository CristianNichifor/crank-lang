"""int.checked_add/sub/mul return number.Error!T and agree across every backend at each type's bounds."""
import ctypes
import tempfile
import textwrap
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import build
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from test_numeric_intrinsics import BITS, INTEGERS, CTYPE, bounds

OPS = ('checked_add', 'checked_sub', 'checked_mul')
SOURCE = 'import "core:number"\nerror Error { include number.Error }\n'
for ty in INTEGERS:
    for op in OPS:
        SOURCE += (f'fn {op}_{ty}_result(a: {ty}, b: {ty}) -> Error!{ty} {{ let r = try int.{op}(a, b) return r }}\n'
                   f'export extern "C" fn {op}_{ty}(a: {ty}, b: {ty}) -> {ty} {{ return {op}_{ty}_result(a, b) catch 0 }}\n'
                   f'fn {op}_{ty}_status(a: {ty}, b: {ty}) -> Error!i32 {{ let r = try int.{op}(a, b) return 0 }}\n'
                   f'export extern "C" fn {op}_{ty}_failed(a: {ty}, b: {ty}) -> i32 {{ return {op}_{ty}_status(a, b) catch 1 }}\n')
CASES = [(f'{op}_{ty}{suffix}', (a, b)) for ty in INTEGERS for op in OPS for suffix in ('', '_failed')
         for a in bounds(ty) for b in bounds(ty)]


def reference(name, args):
    failed = name.endswith('_failed')
    op, ty = name.removesuffix('_failed').rsplit('_', 1)
    bits = BITS[ty]
    low, high = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if ty.startswith('i') else (0, (1 << bits) - 1)
    a, b = args
    exact = {'checked_add': a + b, 'checked_sub': a - b, 'checked_mul': a * b}[op]
    overflow = not low <= exact <= high
    return int(overflow) if failed else (0 if overflow else exact)


class CheckedArithmeticTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct
    generate = scalar.DirectWasmTests.generate
    differential = scalar.DirectWasmTests.differential

    @classmethod
    def setUpClass(cls):
        cls.checker = scalar.DirectWasmTests.checked(cls(), SOURCE)
        cls.ir = lower(cls.checker)
        vm = Interpreter(cls.ir, limit=100000)
        cls.wanted = []
        for name, args in CASES:
            fn = cls.ir.functions[cls.ir.exports[name]]
            cls.wanted.append(vm.invoke(fn, {p.value: Cell(a) for p, a in zip(fn.attrs['params'], args, strict=True)}))

    def test_interpreter_matches_the_exact_result(self):
        for (name, args), got in zip(CASES, self.wanted, strict=True):
            self.assertEqual(got, reference(name, args), (name, args))
        self.assertGreater(sum(1 for (name, _), w in zip(CASES, self.wanted) if name.endswith('_failed') and w), 0)

    def test_direct_and_clang_wasm_match_the_interpreter(self):
        cases = [(name, [repr(a) for a in args]) for name, args in CASES]
        got = [item for start in range(0, len(cases), 400) for item in self.differential(self.checker, cases[start:start + 400])]
        for (name, args), item, want in zip(CASES, got, self.wanted, strict=True):
            self.assertEqual(item, {'value': str(want)}, (name, args))

    def test_native_matches_the_interpreter(self):
        with tempfile.TemporaryDirectory() as temp:
            _, manifest = build(self.ir, Path(temp), target='native')
            native = ctypes.CDLL(str(Path(temp) / 'module.so'))
            for (name, args), want in zip(CASES, self.wanted, strict=True):
                ty = name.removesuffix('_failed').rsplit('_', 1)[-1]
                f = getattr(native, manifest[name]['symbol'])
                f.restype = ctypes.c_int32 if name.endswith('_failed') else CTYPE[ty]
                f.argtypes = [CTYPE[ty]] * 2
                self.assertEqual(f(*args), want, (name, args))


class WideMultiplyHelperTests(unittest.TestCase):
    def test_wide_multiply_need_travels_in_the_helper_set(self):
        # Emission reuse caches a body with its helper set, so the __multi3
        # need must live there rather than in a backend flag.
        from crank_lang.backends.c.backend import CBackend, WIDE_MULTIPLY
        for call in ('try int.checked_mul(a, b)', 'int.saturating_mul(a, b)'):
            source = f'import "core:number"\nerror Error {{ include number.Error }}\nfn mix(a: u64, b: u64) -> Error!u64 {{ let r = {call} return r }}\nfn main() -> i32 {{ let v = mix(3, 5) catch 0 return 0 }}\n'
            backend = CBackend(lower(scalar.DirectWasmTests.checked(self, source)))
            c_source, _ = backend.generate()
            self.assertIn(WIDE_MULTIPLY, backend.helpers, call)
            self.assertIn('__multi3', c_source, call)


class ConstantOverflowTests(unittest.TestCase):
    def test_constant_arithmetic_that_overflows_is_rejected(self):
        from crank_lang.frontend.frontend import compile_source
        for expression in ('2147483647 + 1', '-2147483647 - 2', '65536 * 65536'):
            diagnostics = compile_source(f'fn main() -> i32 {{ let x: i32 = {expression} return x }}')[-1]
            self.assertEqual(diagnostics[0].code, 'E382', expression)
        for expression in ('2147483646 + 1', '-2147483647 - 1', '46340 * 46340'):
            self.assertEqual(compile_source(f'fn main() -> i32 {{ let x: i32 = {expression} return x }}')[-1], [], expression)


CONSTANTS = [('i64', '9223372036854775806 + 1'), ('i64', '-9223372036854775807 - 1'), ('i64', '4294967296 * 2147483647'),
             ('u64', '18446744073709551614 + 1'), ('u64', '4294967296 * 4294967295'), ('u32', '4294967294 + 1'),
             ('i32', '-2147483647 - 1')]


class ContextTypedConstantTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct
    generate = scalar.DirectWasmTests.generate
    differential = scalar.DirectWasmTests.differential

    def test_wide_constant_overflow_is_rejected(self):
        from crank_lang.frontend.frontend import compile_source
        for ty, expression in (('i64', '9223372036854775807 + 1'), ('i64', '-9223372036854775807 - 2'),
                               ('i64', '4294967296 * 4294967296'), ('u64', '18446744073709551615 + 1'),
                               ('u64', '0 - 1'), ('u32', '4294967295 + 1')):
            for body in (f'let x: {ty} = {expression} return 0', ):
                diagnostics = compile_source(f'fn main() -> i32 {{ {body} }}')[-1]
                self.assertEqual([d.code for d in diagnostics][:1], ['E382'], (ty, expression))
            diagnostics = compile_source(f'fn f() -> {ty} {{ return {expression} }}\nfn main() -> i32 {{ return 0 }}')[-1]
            self.assertEqual([d.code for d in diagnostics][:1], ['E382'], (ty, expression))
            diagnostics = compile_source(f'fn main() -> i32 {{ mut x: {ty} = 0 x = {expression} return 0 }}')[-1]
            self.assertEqual([d.code for d in diagnostics][:1], ['E382'], ('assign', ty, expression))
            diagnostics = compile_source(f'fn g(v: {ty}) -> i32 {{ return 0 }}\nfn main() -> i32 {{ return g({expression}) }}')[-1]
            self.assertEqual([d.code for d in diagnostics][:1], ['E382'], ('argument', ty, expression))

    def test_wide_constants_at_the_limits_agree_on_four_backends(self):
        source = ''.join(f'export extern "C" fn c{i}() -> {ty} {{ let x: {ty} = {e} return x }}\n'
                         f'export extern "C" fn r{i}() -> {ty} {{ return {e} }}\n'
                         f'export extern "C" fn a{i}() -> {ty} {{ mut x: {ty} = 0 x = {e} return x }}\n'
                         f'fn same{i}(v: {ty}) -> {ty} {{ return v }}\n'
                         f'export extern "C" fn p{i}() -> {ty} {{ return same{i}({e}) }}\n' for i, (ty, e) in enumerate(CONSTANTS))
        checker = scalar.DirectWasmTests.checked(self, source)
        ir = lower(checker)
        vm = Interpreter(ir, limit=1000)
        names = [f'{p}{i}' for i in range(len(CONSTANTS)) for p in 'crap']
        wanted = [vm.invoke(ir.functions[ir.exports[name]], {}) for name in names]
        exact = [eval(e) for _, e in CONSTANTS]
        self.assertEqual(wanted, [v for v in exact for _ in 'crap'])
        got = self.differential(checker, [(name, []) for name in names])
        self.assertEqual(got, [{'value': str(w)} for w in wanted])
        with tempfile.TemporaryDirectory() as temp:
            _, manifest = build(ir, Path(temp), target='native')
            native = ctypes.CDLL(str(Path(temp) / 'module.so'))
            for name, want in zip(names, wanted, strict=True):
                f = getattr(native, manifest[name]['symbol'])
                f.restype = CTYPE[CONSTANTS[int(name[1:])][0]]
                f.argtypes = []
                self.assertEqual(f(), want, name)


class IntrinsicBodyReuseTests(unittest.TestCase):
    def test_wide_multiply_need_survives_session_body_reuse(self):
        import subprocess, sys
        root = Path(__file__).resolve().parents[1]
        client = textwrap.dedent('''
            from pathlib import Path
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import CBackend
            import sys
            path = Path(sys.argv[1])
            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics, diagnostics
                return CBackend(lower(checker, stable_bindings=True)).generate()[0]
            source = 'fn mix(a: u64, b: u64) -> u64 {{ let r = int.saturating_mul(a, b) return int.wrapping_add(r, 1) }}\\nfn other(a: i32) -> i32 {{ return a + {} }}\\nfn main() -> i32 {{ let v = mix(3, 5) return other(1) }}\\n'
            path.write_text(source.format(1))
            session = CEmissionSession()
            cold = session.compile(path)
            assert cold.body_hits == 0 and cold.eligible_bodies_emitted == 2, (cold.body_hits, cold.eligible_bodies_emitted)
            path.write_text(source.format(2))
            edited = session.compile(path)
            # mix is reused; only other is emitted again.
            assert edited.body_hits == 1 and edited.eligible_bodies_emitted == 1, (edited.body_hits, edited.eligible_bodies_emitted)
            assert '__multi3' in edited.source
            assert edited.source == fresh()
        ''')
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(client)
            result = subprocess.run([sys.executable, '-I', '-S', str(root / 'crank_lang/incremental/semantic_session.py'), str(script),
                                     str(Path(directory) / 'program.crk')], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

if __name__ == '__main__':
    unittest.main()
