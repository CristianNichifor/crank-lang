"""base:int and base:float operations agree across every backend at each type's bounds."""
import ctypes
import json
import math
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import build
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar

INTEGERS = ('i32', 'i64', 'u32', 'u64')
BINARY = ('wrapping_add', 'wrapping_sub', 'wrapping_mul', 'rotate_left', 'rotate_right', 'wrapping_shift_left',
          'saturating_add', 'saturating_sub', 'saturating_mul', 'floor_div', 'floor_rem')
UNARY = ('count_ones', 'leading_zeros', 'trailing_zeros', 'byte_swap')
COUNTED = ('rotate_left', 'rotate_right', 'wrapping_shift_left')
SOURCE = ''.join(f'export fn {op}_{ty}(a: {ty}, b: {ty}) -> {ty} {{ return int.{op}(a, b) }}\n'
                 for ty in INTEGERS for op in BINARY)
SOURCE += ''.join(f'export fn {op}_{ty}(a: {ty}) -> {ty} {{ return int.{op}(a) }}\n' for ty in INTEGERS for op in UNARY)
SOURCE += ''.join(f'export fn {op}_{ty}() -> {ty} {{ return int.{op}({ty}) }}\n'
                  for ty in INTEGERS for op in ('min_value', 'max_value'))
SOURCE += 'export fn root(x: f64) -> f64 { return float.sqrt(x) }\n'
SOURCE += 'export fn root_is_nan(x: f64) -> i32 { let r = float.sqrt(x) if r != r { return 1 } return 0 }\n'
SOURCE += 'export fn root_f32(x: f32) -> f32 { return float.sqrt(x) }\n'


def bounds(ty):
    bits = int(ty[1:])
    if ty.startswith('u'):
        return (0, 1, 2, 3, (1 << (bits - 1)) - 1, 1 << (bits - 1), (1 << bits) - 2, (1 << bits) - 1)
    low, high = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    return (low, low + 1, -2, -1, 0, 1, 2, high - 1, high)


def counts(ty):
    bits = int(ty[1:])
    return tuple(c for c in (0, 1, bits - 1, bits, bits + 1, -1) if ty.startswith('i') or c >= 0)


CASES = []
for ty in INTEGERS:
    for op in BINARY:
        seconds = counts(ty) if op in COUNTED else bounds(ty)
        CASES += [(f'{op}_{ty}', (a, b)) for a in bounds(ty) for b in seconds]
    CASES += [(f'{op}_{ty}', (a,)) for op in UNARY for a in bounds(ty)]
    CASES += [(f'{op}_{ty}', ()) for op in ('min_value', 'max_value')]
ROOTS = (0.0, -0.0, 1.0, 2.0, 0.25, 1e300, 5e-324, -1.0, -1e-300)
CASES += [(name, (x,)) for name in ('root', 'root_is_nan', 'root_f32') for x in ROOTS]
CTYPE = {'i32': ctypes.c_int32, 'i64': ctypes.c_int64, 'u32': ctypes.c_uint32, 'u64': ctypes.c_uint64}
CHILD = (
    'import ctypes, json, sys\n'
    'symbol, ty, args = json.loads(sys.argv[2])\n'
    't = getattr(ctypes, "c_" + {"i": "int", "u": "uint"}[ty[0]] + ty[1:])\n'
    'f = getattr(ctypes.CDLL(sys.argv[1]), symbol); f.restype = t; f.argtypes = [t] * len(args)\n'
    'print(f(*args))\n')


def reference(name, args):
    if name.startswith('root'):
        x = ctypes.c_float(args[0]).value if name == 'root_f32' else args[0]
        r = math.nan if x < 0 else math.sqrt(x)
        return int(r != r) if name == 'root_is_nan' else r
    op, ty = name.rsplit('_', 1)
    bits = int(ty[1:])
    mask = (1 << bits) - 1
    a = args[0] & mask if args else 0
    if op == 'count_ones': r = a.bit_count()
    elif op == 'leading_zeros': r = bits - a.bit_length()
    elif op == 'trailing_zeros': r = bits if a == 0 else (a & -a).bit_length() - 1
    elif op == 'byte_swap': r = int.from_bytes(a.to_bytes(bits // 8, 'little'), 'big')
    elif op in ('min_value', 'max_value'):
        signed = ty.startswith('i')
        return (-(1 << (bits - 1)) if signed else 0) if op == 'min_value' else (1 << (bits - signed)) - 1
    elif op == 'wrapping_shift_left':
        if not 0 <= args[1] < bits: return 'trap'
        r = (a << args[1]) & mask
    elif op.startswith('saturating') or op.startswith('floor'):
        low, high = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if ty.startswith('i') else (0, mask)
        x, y = args
        if op.startswith('floor'):
            if y == 0: return 'trap'
            q = x // y if op == 'floor_div' else x % y
            return 'trap' if not low <= q <= high else q
        exact = {'saturating_add': x + y, 'saturating_sub': x - y, 'saturating_mul': x * y}[op]
        return min(max(exact, low), high)
    elif op.startswith('rotate'):
        c = args[1]
        if not 0 <= c < bits: return 'trap'
        c = c if op == 'rotate_left' else (bits - c) % bits
        r = ((a << c) | (a >> (bits - c))) & mask
    else:
        b = args[1]
        r = {'wrapping_add': args[0] + b, 'wrapping_sub': args[0] - b, 'wrapping_mul': args[0] * b}[op] & mask
    return r - (1 << bits) if ty.startswith('i') and r >> (bits - 1) else r


def same_float(got, want):
    got = float(got)
    if want != want: return got != got
    return got == want and math.copysign(1, got) == math.copysign(1, want)


class NumericIntrinsicTests(unittest.TestCase):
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
                cls.wanted.append(value)
            except Fault as fault:
                assert fault.diagnostic.code in {'R002', 'R005'}, fault.diagnostic.code
                cls.wanted.append('trap')

    def test_interpreter_matches_the_reference_model(self):
        for (name, args), got in zip(CASES, self.wanted, strict=True):
            want = reference(name, args)
            if name == 'root_f32':
                self.assertTrue(same_float(got, want if want != want else float(ctypes.c_float(want).value)), (name, args))
            elif name == 'root':
                self.assertTrue(same_float(got, want), (name, args))
            else:
                self.assertEqual(got, want, (name, args))
        self.assertGreater(sum(w == 'trap' for w in self.wanted), 0)

    def test_direct_and_clang_wasm_match_the_interpreter(self):
        cases = [(name, [repr(a) for a in args]) for name, args in CASES]
        # Chunked so the node harness's argument list stays under the OS limit.
        got = [item for start in range(0, len(cases), 400) for item in self.differential(self.checker, cases[start:start + 400])]
        for (name, args), item, want in zip(CASES, got, self.wanted, strict=True):
            if want == 'trap':
                self.assertEqual(item, {'trap': True}, (name, args))
            elif name.startswith('root') and name != 'root_is_nan':
                bits = int(item['value'], 16) if item['value'] != 'nan' else None
                value = math.nan if bits is None else (struct.unpack('<f', bits.to_bytes(4, 'little'))[0] if name == 'root_f32'
                         else struct.unpack('<d', bits.to_bytes(8, 'little'))[0])
                self.assertTrue(same_float(value, want), (name, args, item))
            else:
                self.assertEqual(item, {'value': str(want)}, (name, args))

    def test_native_matches_the_interpreter(self):
        with tempfile.TemporaryDirectory() as temp:
            _, manifest = build(self.ir, Path(temp), target='native')
            library = str(Path(temp) / 'module.so')
            native = ctypes.CDLL(library)
            for (name, args), want in zip(CASES, self.wanted, strict=True):
                symbol = manifest[name]['symbol']
                ty = name.rsplit('_', 1)[-1]
                if want == 'trap':
                    run = subprocess.run([sys.executable, '-c', CHILD, library, json.dumps([symbol, ty, list(args)])],
                                         capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(run.returncode, 0, (name, args, run.stdout))
                    self.assertEqual(run.stdout, '', (name, args))
                    continue
                f = getattr(native, symbol)
                if name.startswith('root'):
                    t = ctypes.c_float if name == 'root_f32' else ctypes.c_double
                    f.restype, f.argtypes = (ctypes.c_int32 if name == 'root_is_nan' else t), [t]
                    got = f(*args)
                    self.assertTrue(got == want if name == 'root_is_nan' else same_float(got, want), (name, args, got))
                    continue
                f.restype, f.argtypes = CTYPE[ty], [CTYPE[ty]] * len(args)
                self.assertEqual(f(*args), want, (name, args))

    def test_rejects_types_outside_the_domain(self):
        for body, ty in (('int.count_ones(1 as u8)', 'u8'), ('int.wrapping_add(1 as usize, 2 as usize)', 'usize'),
                         ('int.rotate_left(1.0, 2.0)', 'f64'), ('float.sqrt(4 as i64)', 'i64')):
            with self.subTest(body=body):
                _, _, _, diagnostics = compile_source(f'export fn f() -> {ty} {{ return {body} }}')
                self.assertEqual([d.code for d in diagnostics][:1], ['E380'], diagnostics)
        _, _, _, diagnostics = compile_source('export fn f() -> u64 { return int.wrapping_add(1 as u64, 2 as u32) }')
        self.assertTrue(diagnostics)

    def test_constant_operands_that_always_trap_are_rejected(self):
        for body in ('int.rotate_left(a, 32)', 'int.wrapping_shift_left(a, -1)', 'int.floor_div(a, 0)', 'int.floor_rem(a, 0)'):
            with self.subTest(body=body):
                _, _, _, diagnostics = compile_source(f'export fn f(a: i32) -> i32 {{ return {body} }}')
                self.assertEqual([d.code for d in diagnostics][:1], ['E382'], diagnostics)
        _, _, _, diagnostics = compile_source('export fn f(a: i32) -> i32 { return int.wrapping_shift_left(a, 31) }')
        self.assertEqual(diagnostics, [])

    def test_min_and_max_value_take_an_integer_type(self):
        _, _, _, diagnostics = compile_source('export fn f() -> f64 { return int.max_value(f64) }')
        self.assertEqual([d.code for d in diagnostics][:1], ['E380'], diagnostics)

    def test_unqualified_names_stay_unknown(self):
        _, _, _, diagnostics = compile_source('export fn f() -> u64 { return count_ones(1 as u64) }')
        self.assertEqual([d.code for d in diagnostics][:1], ['E101'])


if __name__ == '__main__':
    unittest.main()
