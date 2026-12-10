"""int.checked_add/sub/mul return !T and agree across every backend at each type's bounds."""
import ctypes
import tempfile
import textwrap
import unittest
from pathlib import Path

from backend import build
from ir import lower
from runtime import Cell, Interpreter
import test_direct_wasm as scalar
from test_numeric_intrinsics import INTEGERS, CTYPE, bounds

OPS = ('checked_add', 'checked_sub', 'checked_mul')
SOURCE = ''
for ty in INTEGERS:
    for op in OPS:
        SOURCE += (f'fn {op}_{ty}_result(a: {ty}, b: {ty}) -> !{ty} {{ let r = try int.{op}(a, b) return r }}\n'
                   f'export fn {op}_{ty}(a: {ty}, b: {ty}) -> {ty} {{ return {op}_{ty}_result(a, b) catch 0 }}\n'
                   f'fn {op}_{ty}_status(a: {ty}, b: {ty}) -> !i32 {{ let r = try int.{op}(a, b) return 0 }}\n'
                   f'export fn {op}_{ty}_failed(a: {ty}, b: {ty}) -> i32 {{ return {op}_{ty}_status(a, b) catch 1 }}\n')
CASES = [(f'{op}_{ty}{suffix}', (a, b)) for ty in INTEGERS for op in OPS for suffix in ('', '_failed')
         for a in bounds(ty) for b in bounds(ty)]


def reference(name, args):
    failed = name.endswith('_failed')
    op, ty = name.removesuffix('_failed').rsplit('_', 1)
    bits = int(ty[1:])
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
        from backend import CBackend, WIDE_MULTIPLY
        for call in ('try int.checked_mul(a, b)', 'int.saturating_mul(a, b)'):
            source = f'fn mix(a: u64, b: u64) -> !u64 {{ let r = {call} return r }}\nfn main() -> i32 {{ let v = mix(3, 5) catch 0 return 0 }}\n'
            backend = CBackend(lower(scalar.DirectWasmTests.checked(self, source)))
            c_source, _ = backend.generate()
            self.assertIn(WIDE_MULTIPLY, backend.helpers, call)
            self.assertIn('__multi3', c_source, call)


class ConstantOverflowTests(unittest.TestCase):
    def test_constant_arithmetic_that_overflows_is_rejected(self):
        from frontend import compile_source
        for expression in ('2147483647 + 1', '-2147483647 - 2', '65536 * 65536'):
            diagnostics = compile_source(f'fn main() -> i32 {{ let x: i32 = {expression} return x }}')[-1]
            self.assertEqual(diagnostics[0].code, 'E382', expression)
        for expression in ('2147483646 + 1', '-2147483647 - 1', '46340 * 46340'):
            self.assertEqual(compile_source(f'fn main() -> i32 {{ let x: i32 = {expression} return x }}')[-1], [], expression)


if __name__ == '__main__':
    unittest.main()
