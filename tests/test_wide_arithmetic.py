"""int.add_carry and int.mul_wide agree bit for bit across every backend at each type's limits."""
import ctypes
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import build
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from test_numeric_intrinsics import CTYPE, bounds

TYPES = ('u32', 'u64')
SOURCE = ''
for ty in TYPES:
    SOURCE += (f'fn wide_{ty}(a: {ty}, b: {ty}) -> int.Wide({ty}) {{ return int.mul_wide(a, b) }}\n'
               f'export extern "C" fn low_{ty}(a: {ty}, b: {ty}) -> {ty} {{ let w = wide_{ty}(a, b) return w.low }}\n'
               f'export extern "C" fn high_{ty}(a: {ty}, b: {ty}) -> {ty} {{ let w: int.Wide({ty}) = int.mul_wide(a, b) return w.high }}\n'
               f'export extern "C" fn value_{ty}(a: {ty}, b: {ty}, c: i32) -> {ty} {{ let r = int.add_carry(a, b, c == 1) return r.value }}\n'
               f'export extern "C" fn carry_{ty}(a: {ty}, b: {ty}, c: i32) -> i32 {{ let r: int.Carry({ty}) = int.add_carry(a, b, c == 1) if r.carry {{ return 1 }} return 0 }}\n')
CASES = [(f'{op}_{ty}', (a, b) if op in ('low', 'high') else (a, b, c)) for ty in TYPES for op in ('low', 'high', 'value', 'carry')
         for a in bounds(ty) for b in bounds(ty) for c in ((0,) if op in ('low', 'high') else (0, 1))]


def reference(name, args):
    op, ty = name.split('_')
    bits = int(ty[1:])
    mask = (1 << bits) - 1
    if op in ('low', 'high'):
        product = args[0] * args[1]
        return product & mask if op == 'low' else product >> bits
    total = args[0] + args[1] + args[2]
    return total & mask if op == 'value' else int(total > mask)


class WideArithmeticTests(unittest.TestCase):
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
                ty = name.split('_')[1]
                f = getattr(native, manifest[name]['symbol'])
                f.restype = ctypes.c_int32 if name.startswith('carry') else CTYPE[ty]
                f.argtypes = [CTYPE[ty]] * 2 + [ctypes.c_int32] * (len(args) - 2)
                self.assertEqual(f(*args), want, (name, args))


class WideRecordTests(unittest.TestCase):
    def test_signed_and_narrow_operands_are_rejected(self):
        from crank_lang.frontend.frontend import compile_source
        for call in ('int.mul_wide(a, a)', 'int.add_carry(a, a, false)'):
            diagnostics = compile_source(f'fn main() -> i32 {{ let a: i64 = 3 let r = {call} return 0 }}')[-1]
            self.assertEqual([d.code for d in diagnostics][:1], ['E380'], call)

    def test_records_are_injected_only_when_used(self):
        checker = scalar.DirectWasmTests.checked(self, 'fn main() -> i32 { return 0 }')
        self.assertFalse(any(name.startswith('int.') for name in checker.records))


if __name__ == '__main__':
    unittest.main()
