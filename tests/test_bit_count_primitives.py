"""count_trailing_zeros and count_leading_zeros agree across every backend."""
import ctypes
import tempfile
import unittest
from pathlib import Path

from backend import build
from frontend import compile_source
from ir import lower
from runtime import Cell, Interpreter
import test_direct_wasm as scalar

SOURCE = """
export fn ctz(a: u64) -> u32 { return count_trailing_zeros(a) }
export fn clz(a: u64) -> u32 { return count_leading_zeros(a) }
export fn slot(a: u64) -> u64 { return (count_trailing_zeros(a) >> 3) as u64 }
"""
MAX = (1 << 64) - 1
WORDS = [0, 1, 2, 3, 128, 0x8000, 0xFFFFFFFF, 1 << 32, (1 << 63) - 1, 1 << 63, 0x8080808080808080,
         0x9E3779B97F4A7C15, MAX - 1, MAX] + [1 << i for i in range(64)] + [MAX << i & MAX for i in range(64)]
CASES = [(name, (word,)) for name in ('ctz', 'clz', 'slot') for word in WORDS]


def ctz(word):
    return (word & -word).bit_length() - 1 if word else 64


MODEL = {'ctz': ctz, 'clz': lambda word: 64 - word.bit_length(), 'slot': lambda word: ctz(word) >> 3}


class BitCountPrimitiveTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct
    generate = scalar.DirectWasmTests.generate
    differential = scalar.DirectWasmTests.differential

    @classmethod
    def setUpClass(cls):
        cls.checker = scalar.DirectWasmTests.checked(cls(), SOURCE)
        cls.ir = lower(cls.checker)
        vm, cls.wanted = Interpreter(cls.ir, limit=100000), []
        for name, args in CASES:
            fn = cls.ir.functions[cls.ir.exports[name]]
            value = vm.invoke(fn, {p.value: Cell(a) for p, a in zip(fn.attrs['params'], args, strict=True)})
            cls.wanted.append({'value': str(value)})

    def test_interpreter_matches_the_reference_model(self):
        for (name, args), got in zip(CASES, self.wanted, strict=True):
            self.assertEqual(got, {'value': str(MODEL[name](*args))}, (name, args))

    def test_direct_and_clang_wasm_match_the_interpreter(self):
        cases = [(name, [str(a) for a in args]) for name, args in CASES]
        self.assertEqual(self.differential(self.checker, cases), self.wanted)

    def test_native_matches_the_interpreter(self):
        with tempfile.TemporaryDirectory() as temp:
            _, manifest = build(self.ir, Path(temp), target='native')
            native = ctypes.CDLL(str(Path(temp) / 'module.so'))
            for (name, args), want in zip(CASES, self.wanted, strict=True):
                f = getattr(native, manifest[name]['symbol'])
                f.restype, f.argtypes = ctypes.c_uint64 if name == 'slot' else ctypes.c_uint32, [ctypes.c_uint64]
                self.assertEqual({'value': str(f(*args))}, want, (name, args))

    def test_rejects_wrong_operand_types(self):
        for body in ('count_trailing_zeros(1 as i64)', 'count_leading_zeros(1 as u32)',
                     'count_trailing_zeros(1 as u64, 2 as u64)'):
            with self.subTest(body=body):
                _, _, _, diagnostics = compile_source(f'export fn f() -> u32 {{ return {body} }}')
                self.assertTrue(diagnostics)


if __name__ == '__main__':
    unittest.main()
