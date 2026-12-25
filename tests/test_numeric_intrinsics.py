"""base:int and base:float operations agree across every backend at each type's bounds."""
import ctypes
import json
import math
import re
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

INTEGERS = ('i32', 'i64', 'u32', 'u64', 'usize', 'u8', 'i8', 'i16', 'u16')
BITS = {ty: 64 if ty == 'usize' else int(ty[1:]) for ty in INTEGERS}
BINARY = ('wrapping_add', 'wrapping_sub', 'wrapping_mul', 'rotate_left', 'rotate_right', 'wrapping_shift_left',
          'saturating_add', 'saturating_sub', 'saturating_mul', 'floor_div', 'floor_rem')
UNARY = ('count_ones', 'leading_zeros', 'trailing_zeros', 'byte_swap')
COUNTED = ('rotate_left', 'rotate_right', 'wrapping_shift_left')
CHECKED = ('checked_add', 'checked_sub', 'checked_mul')
LITERAL = {'left3': 'rotate_left', 'right3': 'rotate_right', 'shift3': 'wrapping_shift_left'}
FAILED = 77  # what a failed checked operation is turned into
# (target, source) of every int.truncate.
CUTS = [(to, ty) for ty in INTEGERS for to in INTEGERS if BITS[to] <= BITS[ty]]
SOURCE = 'import "core:number"\n'
SOURCE += ''.join(f'export extern "C" fn {op}_{ty}(a: {ty}, b: {ty}) -> {ty} {{ return int.{op}(a, b) }}\n'
                 for ty in INTEGERS for op in BINARY)
SOURCE += ''.join(f'export extern "C" fn {op}_{ty}(a: {ty}) -> {ty} {{ return int.{op}(a) }}\n' for ty in INTEGERS for op in UNARY
                  if op != 'byte_swap' or BITS[ty] > 8)
SOURCE += ''.join(f'fn try_{op}_{ty}(a: {ty}, b: {ty}) -> number.Error!{ty} {{ let r = try int.{op}(a, b) return r }}\n'
                  f'export extern "C" fn {op}_{ty}(a: {ty}, b: {ty}) -> {ty} {{ return try_{op}_{ty}(a, b) catch {FAILED} }}\n'
                  for ty in INTEGERS for op in CHECKED)
# A literal count leaves out the range check.
SOURCE += ''.join(f'export extern "C" fn {name}_{ty}(a: {ty}) -> {ty} {{ return int.{op}(a, 3) }}\n'
                  for ty in INTEGERS for name, op in LITERAL.items())
SOURCE += ''.join(f'export extern "C" fn truncate_{to}_from_{ty}(a: {ty}) -> {to} {{ return int.truncate({to}, a) }}\n' for to, ty in CUTS)
SOURCE += ''.join(f'export extern "C" fn {op}_{ty}() -> {ty} {{ return int.{op}({ty}) }}\n'
                  for ty in INTEGERS for op in ('min_value', 'max_value'))
SOURCE += 'export extern "C" fn root(x: f64) -> f64 { return float.sqrt(x) }\n'
SOURCE += 'export extern "C" fn root_is_nan(x: f64) -> i32 { let r = float.sqrt(x) if r != r { return 1 } return 0 }\n'
SOURCE += 'export extern "C" fn root_f32(x: f32) -> f32 { return float.sqrt(x) }\n'


def bounds(ty):
    bits = BITS[ty]
    if ty.startswith('u'):
        return (0, 1, 2, 3, (1 << (bits - 1)) - 1, 1 << (bits - 1), (1 << bits) - 2, (1 << bits) - 1)
    low, high = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    return (low, low + 1, -2, -1, 0, 1, 2, high - 1, high)


def cut_values(to, ty):
    """The edges of the source and, where it holds them, the numbers around the edges of the target."""
    low, high = bounds(ty)[0], bounds(ty)[-1]
    edges = {sign * (1 << k) + d for k in (BITS[to] - 1, BITS[to]) for sign in (1, -1) for d in (-1, 0, 1)}
    return sorted(set(bounds(ty)) | {v for v in edges if low <= v <= high})


def counts(ty):
    bits = BITS[ty]
    return tuple(c for c in (0, 1, bits - 1, bits, bits + 1, -1) if ty.startswith('i') or c >= 0)


CASES = []
for ty in INTEGERS:
    for op in BINARY:
        seconds = counts(ty) if op in COUNTED else bounds(ty)
        CASES += [(f'{op}_{ty}', (a, b)) for a in bounds(ty) for b in seconds]
    CASES += [(f'{op}_{ty}', (a,)) for op in UNARY if op != 'byte_swap' or BITS[ty] > 8 for a in bounds(ty)]
    CASES += [(f'{op}_{ty}', (a, b)) for op in CHECKED for a in bounds(ty) for b in bounds(ty)]
    CASES += [(f'{op}_{ty}', ()) for op in ('min_value', 'max_value')]
CASES += [(f'{op}_{ty}', (a,)) for ty in INTEGERS for op in LITERAL for a in bounds(ty)]
CASES += [(f'truncate_{to}_from_{ty}', (a,)) for to, ty in CUTS for a in cut_values(to, ty)]
ROOTS = (0.0, -0.0, 1.0, 2.0, 0.25, 1e300, 5e-324, -1.0, -1e-300)
CASES += [(name, (x,)) for name in ('root', 'root_is_nan', 'root_f32') for x in ROOTS]
CTYPE = {ty: getattr(ctypes, f"c_{'u' if ty[0] == 'u' else ''}int{BITS[ty]}") for ty in INTEGERS}
# Runs each call in a fork, where a trap exits with the signal's number; prints the calls that ended otherwise.
# The trap instruction raises SIGILL on x86-64 and SIGTRAP on AArch64.
CHILD = (
    'import ctypes, json, os, signal, sys\n'
    'library, libc = ctypes.CDLL(sys.argv[1]), ctypes.CDLL(None)\n'
    'libc.signal.argtypes = [ctypes.c_int, ctypes.c_void_p]\n'
    'TRAPS = (signal.SIGILL, signal.SIGTRAP)\n'
    'for number in TRAPS: libc.signal(number, ctypes.cast(libc._exit, ctypes.c_void_p))\n'
    'for symbol, ty, args in json.load(sys.stdin):\n'
    '    f = getattr(library, symbol); t = getattr(ctypes, ty); f.restype, f.argtypes = t, [t] * len(args)\n'
    '    pid = os.fork()\n'
    '    if pid == 0:\n'
    '        os.dup2(os.open(os.devnull, os.O_WRONLY), 2); f(*args); os._exit(0)\n'
    '    if os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) not in TRAPS: print(symbol, args)\n')


def reference(name, args):
    if name.startswith('root'):
        x = ctypes.c_float(args[0]).value if name == 'root_f32' else args[0]
        r = math.nan if x < 0 else math.sqrt(x)
        return int(r != r) if name == 'root_is_nan' else r
    op, ty = name.rsplit('_', 1)
    if op in LITERAL: op, args = LITERAL[op], (args[0], 3)
    if op.startswith('truncate'): op, ty = 'truncate', name.split('_')[1]
    bits = BITS[ty]
    mask = (1 << bits) - 1
    a = args[0] & mask if args else 0
    if op == 'truncate': r = a
    elif op in CHECKED:
        exact = {'checked_add': args[0] + args[1], 'checked_sub': args[0] - args[1], 'checked_mul': args[0] * args[1]}[op]
        return exact if bounds(ty)[0] <= exact <= bounds(ty)[-1] else FAILED
    elif op == 'count_ones': r = a.bit_count()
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
                assert fault.diagnostic.code in {'R002', 'R005', 'R007'}, fault.diagnostic.code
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
        # Keep each differential run bounded even for the full input set.
        got = [item for start in range(0, len(cases), 2000) for item in self.differential(self.checker, cases[start:start + 2000])]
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
            checked = Path(temp) / 'checked.so'
            subprocess.run(['clang', '-std=c11', '-O1', '-fPIC', '-shared', '-fsanitize=undefined', '-fsanitize-trap=undefined',
                            '-fvisibility=default', str(Path(temp) / 'module.c'), '-lm', '-o', str(checked)], check=True, capture_output=True)
            traps, returned = [], []
            for (name, args), want in zip(CASES, self.wanted, strict=True):
                symbol = manifest[name]['symbol']
                ty = name.rsplit('_', 1)[-1]
                if want == 'trap':
                    traps.append([symbol, CTYPE[ty].__name__, list(args)])
                    continue
                f = getattr(native, symbol)
                if name.startswith('root'):
                    t = ctypes.c_float if name == 'root_f32' else ctypes.c_double
                    f.restype, f.argtypes = (ctypes.c_int32 if name == 'root_is_nan' else t), [t]
                    got = f(*args)
                    self.assertTrue(got == want if name == 'root_is_nan' else same_float(got, want), (name, args, got))
                    continue
                result = name.split('_')[1] if name.startswith('truncate') else ty
                f.restype, f.argtypes = CTYPE[result], [CTYPE[ty]] * len(args)
                self.assertEqual(f(*args), want, (name, args))
                returned.append([symbol, CTYPE[ty].__name__, list(args)])
            # Under -fsanitize=undefined every call that returned still returns.
            run = subprocess.run([sys.executable, '-c', CHILD, str(checked)], input=json.dumps(returned),
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual((run.returncode, len(run.stdout.splitlines())), (0, len(returned)), run.stderr[-2000:])
            run = subprocess.run([sys.executable, '-c', CHILD, library], input=json.dumps(traps),
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual((run.returncode, run.stdout), (0, ''), run.stderr[-2000:])

    def test_rejects_types_outside_the_domain(self):
        for body, ty in (('int.byte_swap(1 as u8)', 'u8'), ('int.byte_swap(1 as i8)', 'i8'),
                         ('int.truncate(u32, 1 as u16)', 'u32'), ('int.truncate(i64, 1)', 'i64'),
                         ('int.truncate(f32, 1)', 'f32'), ('int.truncate(u8, 1.5)', 'u8'), ('int.truncate(1, 1)', 'u8'),
                         ('int.count_ones(true)', 'bool'), ('int.mul_wide(1 as u16, 2 as u16)', 'u16'),
                         ('int.rotate_left(1.0, 2.0)', 'f64'), ('float.sqrt(4 as i64)', 'i64')):
            with self.subTest(body=body):
                _, _, _, diagnostics = compile_source(f'export fn f() -> {ty} {{ return {body} }}')
                self.assertEqual([d.code for d in diagnostics][:1], ['E380'], diagnostics)
        _, _, _, diagnostics = compile_source('export fn f() -> u64 { return int.wrapping_add(1 as u64, 2 as u32) }')
        self.assertTrue(diagnostics)

    def test_constant_operands_that_always_trap_are_rejected(self):
        for ty, count in (('i8', 8), ('u16', 16)):
            _, _, _, diagnostics = compile_source(f'export fn f(a: {ty}) -> {ty} {{ return int.rotate_left(a, {count}) }}')
            self.assertEqual([d.code for d in diagnostics][:1], ['E382'], diagnostics)
        for body in ('int.rotate_left(a, 32)', 'int.wrapping_shift_left(a, -1)', 'int.floor_div(a, 0)', 'int.floor_rem(a, 0)'):
            with self.subTest(body=body):
                _, _, _, diagnostics = compile_source(f'export fn f(a: i32) -> i32 {{ return {body} }}')
                self.assertEqual([d.code for d in diagnostics][:1], ['E382'], diagnostics)
        _, _, _, diagnostics = compile_source('export fn f(a: i32) -> i32 { return int.wrapping_shift_left(a, 31) }')
        self.assertEqual(diagnostics, [])

    def test_min_and_max_value_take_an_integer_type(self):
        _, _, _, diagnostics = compile_source('export fn f() -> f64 { return int.max_value(f64) }')
        self.assertEqual([d.code for d in diagnostics][:1], ['E380'], diagnostics)

    def test_min_and_max_value_have_the_type_that_is_named(self):
        uses = ('let x = LIMIT', 'mut x = LIMIT', 'let x = same(LIMIT)', 'let a = [2]TYPE { LIMIT, LIMIT }\nlet x = a[1]',
                'let r = Held { value: LIMIT }\nlet x = r.value', 'let x = LIMIT & LIMIT', 'let x = LIMIT\nassert(x == LIMIT and LIMIT == x)',
                'let x = LIMIT\nmatch x { 7 { return } _ { } }', 'let x = LIMIT + 0', 'let x: TYPE = LIMIT')
        for ty in INTEGERS:
            for op in ('min_value', 'max_value'):
                for use in uses:
                    with self.subTest(ty=ty, op=op, use=use):
                        text = ('type Held { value: TYPE }\nfn same(comptime T: Type, v: T) -> T { return v }\nfn read(v: TYPE) { print(v) }\n'
                                f'fn main() {{\n{use}\nread(x)\n}}').replace('LIMIT', f'int.{op}({ty})').replace('TYPE', ty)
                        _, _, checker, diagnostics = compile_source(text)
                        self.assertEqual(diagnostics, [])
                        lines = []
                        Interpreter(lower(checker), lines.append).run()
                        self.assertEqual(lines, [str(reference(f'{op}_{ty}', ()))])

    def test_a_limit_of_another_type_says_what_to_write(self):
        for want, limit, got, hint in (
                ('u64', 'int.max_value(u32)', 'u32', 'Write int.max_value(u64) for the limit of u64, or int.max_value(u32) as u64 for that of u32.'),
                ('i64', 'int.min_value(i8)', 'i8', 'Write int.min_value(i64) for the limit of i64, or int.min_value(i8) as i64 for that of i8.'),
                ('f64', 'int.max_value(u32)', 'u32', 'Write int.max_value(u32) as f64.'),
                ('bool', 'int.max_value(u32)', 'u32', '')):
            with self.subTest(want=want, limit=limit):
                _, _, _, diagnostics = compile_source(f'fn main() {{ let x: {want} = {limit}\nprint(x) }}')
                self.assertEqual([(d.code, d.message, d.hint) for d in diagnostics], [('E103', f'Expected {want}, found {got}', hint)])
                for written in re.findall(r'(int\.m\w+\(\w+\)(?: as \w+)?)', hint):
                    self.assertEqual(compile_source(f'fn main() {{ let x: {want} = {written}\nprint(x) }}')[3], [])

    def test_unqualified_names_stay_unknown(self):
        _, _, _, diagnostics = compile_source('export fn f() -> u64 { return count_ones(1 as u64) }')
        self.assertEqual([d.code for d in diagnostics][:1], ['E101'])


if __name__ == '__main__':
    unittest.main()
