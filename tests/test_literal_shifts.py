"""Checked literal shifts, observable evaluation order, and direct lowering shape."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import build as build_clang
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend, build as build_direct
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar


TYPES = {'u8': 8, 'u32': 32, 'i32': 32, 'u64': 64, 'i64': 64, 'usize': 64}
OPS = [('left', '<<'), ('right', '>>')]
FIXTURES = Path(__file__).parent / 'pass'


def values(ty, bits, count):
    signed = ty.startswith('i')
    lo = -(1 << (bits - 1)) if signed else 0
    hi = (1 << (bits - int(signed))) - 1
    probes = {lo, lo + 1, -3, -2, -1, 0, 1, 2, hi - 1, hi}
    if 0 <= count < bits:
        # Probe both sides of each exact overflow threshold.
        for bound in (lo >> count, hi >> count):
            probes.update([bound - 1, bound, bound + 1])
    return sorted(x for x in probes if lo <= x <= hi)


def expected(ty, op, x, count):
    bits = TYPES[ty]
    if not 0 <= count < bits:
        return 'R007'
    value = x >> count if op == '>>' else x * (1 << count)
    signed = ty.startswith('i')
    if not (-(1 << (bits - 1)) if signed else 0) <= value < (1 << (bits - int(signed))):
        return 'R002'
    return value


class LiteralShiftTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    execute = scalar.DirectWasmTests.execute

    def compare(self, checker, vectors):
        ir = lower(checker)
        vm = Interpreter(ir)
        cases, wasm_results = [], []
        for name, args, result in vectors:
            fn = ir.functions[ir.exports[name]]
            inputs = {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], args, strict=True)}
            try:
                actual = vm.invoke(fn, inputs)
            except Fault as fault:
                actual = fault.diagnostic.code
            self.assertEqual(actual, result, (name, args))
            cases.append((name, [str(a) for a in args]))
            wasm_results.append({'trap': True} if isinstance(result, str) else {'value': str(result)})
        for backend in ('direct', 'clang-debug', 'clang-release') if scalar.CLANG else ('direct',):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as temp:
                out = Path(temp)
                if backend == 'direct':
                    build_direct(ir, out)
                else:
                    build_clang(ir, out, target='wasm', optimize=(backend == 'clang-release'))
                got = self.execute(out, cases)
                self.assertEqual(len(got), len(cases))
                for case, actual, want in zip(cases, got, wasm_results, strict=True):
                    self.assertEqual(actual, want, case)

    def test_literal_and_dynamic_boundaries(self):
        functions, vectors = [], []
        for ty, bits in TYPES.items():
            counts = [0, 1, bits - 1, bits] + ([-1] if ty.startswith('i') else [])
            for label, op in OPS:
                dynamic = f'dynamic_{label}_{ty}'
                functions.append(f'export extern "C" fn {dynamic}(x: {ty}, n: {ty}) -> {ty} {{ return x {op} n }}')
                for count in counts:
                    literal = f'{label}_{ty}_' + ('minus_one' if count == -1 else str(count))
                    functions.append(f'export extern "C" fn {literal}(x: {ty}) -> {ty} {{ return x {op} {count} }}')
                    for x in values(ty, bits, count):
                        want = expected(ty, op, x, count)
                        vectors.append((literal, [x], want))
                        vectors.append((dynamic, [x, count], want))
        self.compare(self.checked('\n'.join(functions)), vectors)

    def test_unsigned_negative_count_preserves_source_diagnostic(self):
        for ty in ('u8', 'u32', 'u64', 'usize'):
            for _, op in OPS:
                with self.subTest(ty=ty, op=op):
                    diagnostics = compile_source(f'fn f(x:{ty})->{ty} {{ return x {op} -1 }}')[-1]
                    self.assertEqual([d.code for d in diagnostics], ['E103'])

    def test_shift_order_in_addressable_storage(self):
        source = (FIXTURES / 'literal-shift-effects.crk').read_text() + """
            export extern "C" fn checked(x: i32) -> i32 { return bad_count(x) catch 42 }
            export extern "C" fn negative(x: i32) -> i32 { return bad_negative(x) catch 21 }
            export extern "C" fn effects(x: i32) -> i32 {
                mut row = Row {value: x, calls: 0}
                let a = take(mut row) << 0
                let b = take(mut row) << 1
                let c = take(mut row) >> 1
                assert_equal(row.calls, 3)
                return a + b + c
            }
            export extern "C" fn narrow(x: u8) -> u8 {
                let lanes = [2]u8 {0, x}
                return lanes[1] << 7
            }
        """
        vectors = [('checked', [-1], 42), ('checked', [0], 'R007'),
                   ('negative', [0], 'R007'), ('negative', [-1], 21),
                   ('effects', [-3], -11), ('effects', [0], 0), ('effects', [4], 14),
                   ('narrow', [1], 128), ('narrow', [2], 'R002')]
        self.compare(self.checked(source), vectors * 2)

    def test_literal_helper_elision_and_fallbacks(self):
        for ty, bits in TYPES.items():
            with self.subTest(ty=ty, identity=True):
                def binary(expr):
                    source = f'export fn f(x:{ty})->{ty} {{ return {expr} }}'
                    return DirectWasmBackend(self.checked(source)).generate()[0]

                self.assertEqual(binary('x << 0'), binary('x'))
            parts = []
            for label, op in OPS:
                for k in (0, 1, bits - 1):
                    parts.append(f'export extern "C" fn {label}_{k}(x:{ty})->{ty} {{ return x {op} {k} }}')
            candidate = DirectWasmBackend(self.checked('\n'.join(parts)))
            candidate.generate()
            with self.subTest(ty=ty):
                for _, op in OPS:
                    self.assertNotIn(('arithmetic', op, ty), candidate.numeric_forms)
            for rhs in (str(bits), f'(1 as {ty})', 'n', *(['-1'] if ty.startswith('i') else [])):
                with self.subTest(ty=ty, rhs=rhs):
                    src = '\n'.join(f'export extern "C" fn {label}(x:{ty}, n:{ty})->{ty} {{ return x {op} {rhs} }}'
                                    for label, op in OPS)
                    fallback = DirectWasmBackend(self.checked(src))
                    fallback.generate()
                    for _, op in OPS:
                        self.assertIn(('arithmetic', op, ty), fallback.numeric_forms)

    def test_freestanding_budget_evidence_for_checked_shift(self):
        checker = self.checked("""
            export extern "C" fn bit(x: u8) -> u8 { return x << 7 }
            export extern "C" fn rotate_part(x: u32) -> u32 { return x >> 3 }
        """)
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            build_direct(checker, out, profile='freestanding', wasm_memory_pages=2)
            digest = hashlib.sha256((out / 'module.wasm').read_bytes()).hexdigest()
            profile = json.loads((out / 'module.profile.json').read_text())
            memory = json.loads((out / 'module.memory.json').read_text())
            self.assertEqual(profile['wasm'], {'imports': 0, 'memory_grow': 0, 'allocator': False,
                                               'sha256': digest})
            self.assertEqual((memory['initial_pages'], memory['max_pages'], memory['sha256']), (2, 2, digest))
            self.assertEqual(self.execute(out, [('bit', ['2']), ('bit', ['1']), ('rotate_part', ['4294967295'])]),
                             [{'trap': True}, {'value': '128'}, {'value': '536870911'}])
