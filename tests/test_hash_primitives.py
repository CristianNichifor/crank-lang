"""wrapping_add, wrapping_mul and load_little_endian agree across every backend."""
import ctypes
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from native_fixture import temporary_library
from crank_lang.backends.c.backend import build
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar

SOURCE = """
fn word(bytes: []u8, at: usize) -> u64 { return load_little_endian(bytes, u64, at) }
fn narrow(bytes: []u8, at: usize) -> u64 { return load_little_endian(bytes, u32, at) as u64 }
export extern "C" fn add(a: u64, b: u64) -> u64 { return int.wrapping_add(a, b) }
export extern "C" fn mul(a: u64, b: u64) -> u64 { return int.wrapping_mul(a, b) }
export extern "C" fn mix(a: u64, b: u64) -> u64 { return int.wrapping_mul(int.wrapping_add(a, b), 11400714819323198485) }
export extern "C" fn load(at: usize) -> u64 {
    let data = [11]u8 {1, 2, 3, 4, 5, 6, 7, 128, 255, 0, 9}
    return word(data, at)
}
export extern "C" fn load_short(at: usize) -> u64 {
    let data = [7]u8 {1, 2, 3, 4, 5, 6, 7}
    return word(data, at)
}
export extern "C" fn load_exact(at: usize) -> u64 {
    let data = [8]u8 {255, 254, 253, 252, 251, 250, 249, 248}
    return word(data, at)
}
export extern "C" fn half(at: usize) -> u64 {
    let data = [11]u8 {1, 2, 3, 4, 5, 6, 7, 128, 255, 0, 9}
    return narrow(data, at)
}
export extern "C" fn half_short(at: usize) -> u64 {
    let data = [7]u8 {1, 2, 3, 4, 5, 6, 7}
    return narrow(data, at)
}
export extern "C" fn half_exact(at: usize) -> u64 {
    let data = [8]u8 {255, 254, 253, 252, 251, 250, 249, 248}
    return narrow(data, at)
}
"""
MAX = (1 << 64) - 1
U64 = (0, 1, 2, 0xFFFFFFFF, 1 << 32, (1 << 63) - 1, 1 << 63, 0x9E3779B97F4A7C15, MAX - 1, MAX)
OFFSETS = (0, 1, 2, 3, 4, 8, 11, 1 << 32, (1 << 32) + 1, (1 << 63) - 1, 1 << 63, MAX - 8, MAX - 7, MAX)
CASES = [(name, (a, b)) for name in ('add', 'mul', 'mix') for a in U64 for b in U64]
CASES += [(name, (at,)) for name in ('load', 'load_short', 'load_exact', 'half', 'half_short', 'half_exact') for at in OFFSETS]
BYTES = {'load': bytes([1, 2, 3, 4, 5, 6, 7, 128, 255, 0, 9]), 'load_short': bytes(range(1, 8)),
         'load_exact': bytes(range(255, 247, -1))}
BYTES |= {name.replace('load', 'half'): data for name, data in BYTES.items()}
CHILD = (
    'import ctypes, json, sys\n'
    'symbol, args = json.loads(sys.argv[2])\n'
    'f = getattr(ctypes.CDLL(sys.argv[1]), symbol); f.restype = ctypes.c_uint64\n'
    'f.argtypes = [ctypes.c_uint64] * len(args)\n'
    'print(f(*args))\n')


class HashPrimitiveTests(unittest.TestCase):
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
            try:
                value = vm.invoke(fn, {p.value: Cell(a) for p, a in zip(fn.attrs['params'], args, strict=True)})
                cls.wanted.append({'value': str(value)})
            except Fault as fault:
                assert fault.diagnostic.code == 'R004', fault.diagnostic.code
                cls.wanted.append({'trap': True})

    def test_interpreter_matches_the_reference_model(self):
        operations = {'add': lambda a, b: (a + b) & MAX, 'mul': lambda a, b: (a * b) & MAX,
                      'mix': lambda a, b: ((a + b) * 11400714819323198485) & MAX}
        for (name, args), got in zip(CASES, self.wanted, strict=True):
            if name in operations:
                want = {'value': str(operations[name](*args))}
            elif args[0] + (width := 8 if name.startswith('load') else 4) <= len(BYTES[name]):
                want = {'value': str(int.from_bytes(BYTES[name][args[0]:args[0] + width], 'little'))}
            else:
                want = {'trap': True}
            self.assertEqual(got, want, (name, args))
        # Words load at offsets 0..3 of 11 bytes and 0 of 8; halves at the listed
        # offsets up to 4 of 11 and of 8 bytes and up to 3 of 7.
        self.assertEqual(sum('trap' in item for item in self.wanted), 6 * len(OFFSETS) - 5 - 14)

    def test_direct_and_clang_wasm_match_the_interpreter(self):
        cases = [(name, [str(a) for a in args]) for name, args in CASES]
        self.assertEqual(self.differential(self.checker, cases), self.wanted)

    def test_native_matches_the_interpreter(self):
        with tempfile.TemporaryDirectory() as temp:
            _, manifest = build(self.ir, Path(temp), target='native')
            library = str(Path(temp) / 'module.so')
            with temporary_library(library) as native:
                for (name, args), want in zip(CASES, self.wanted, strict=True):
                    symbol = manifest[name]['symbol']
                    if 'trap' in want:
                        # A trap aborts the process, so it runs in a child.
                        run = subprocess.run([sys.executable, '-c', CHILD, library, json.dumps([symbol, list(args)])],
                                             capture_output=True, text=True, timeout=30)
                        self.assertNotEqual(run.returncode, 0, (name, args, run.stdout))
                        self.assertEqual(run.stdout, '', (name, args))
                        continue
                    f = getattr(native, symbol)
                    f.restype, f.argtypes = ctypes.c_uint64, [ctypes.c_uint64] * len(args)
                    self.assertEqual({'value': str(f(*args))}, want, (name, args))

    def test_rejects_wrong_operand_types(self):
        for body in ('int.wrapping_add(1 as i64, 2 as i64)', 'int.wrapping_mul(1 as u64)',
                     'load_little_endian(1 as u64, u64, 0 as usize)', 'load_little_endian(1 as u64, u32, 0 as usize) as u64'):
            with self.subTest(body=body):
                _, _, _, diagnostics = compile_source(f'export extern "C" fn f() -> u64 {{ return {body} }}')
                self.assertTrue(diagnostics)


if __name__ == '__main__':
    unittest.main()
