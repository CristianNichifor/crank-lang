"""Differential checked-numeric boundaries: Direct Wasm vs Clang Wasm vs interpreter.

Every case is one call of a parameterized export in one generated module, so
the suite stays fast while each operand pair is still observed independently.
After a trap the runner discards the instance and continues on a fresh one,
so one trap cannot mask, or leave state behind for, a later case.

Case enumeration is deterministic (no randomness; every list is sorted):

* Integer types i8, i16, i32, i64, u8, u16, u32, u64, usize. Operand set per type: MIN,
  MIN+1, MAX, MAX-1, 0, 1, 2, -1 and -2 when signed, and for k in
  {w/2-1, w/2, w-2, w-1}: 2**k-1, 2**k, 2**k+1 and their negations when they
  fit. Binary + - * / % & | ^ and comparisons == != < <= > >= run on every
  ordered pair of that set. Shifts << >> run every operand against counts 0,
  1, w-1, w, w+1, 2w, MAX (and -1, MIN when signed). Unary negation runs on
  every operand (it is admitted for unsigned types and traps unless zero).
* Float types f32, f64. Operand set: +-0, +-1, 0.5, 1.5, -2.5, 3, largest
  finite, -largest finite, smallest normal, smallest subnormal, +-inf, NaN
  (values rounded to the type). + - * / and all comparisons run on every
  ordered pair; negation on every operand; sqrt on f64, and on f32 through
  sqrt(x as f64) as f32 because the language's sqrt takes f64.
* Casts: every ordered pair of the eleven types. Integer sources use their
  operand set plus each target boundary (MIN-1, MIN, MAX, MAX+1) that the
  source can hold. Float sources use the float operand set plus, for every
  integer type, its exclusive upper bound 2**n and inclusive lower bound and
  their nearest neighbours in the source format, and -0.99, 0.99, 255.5.

Outcomes are exact integers, IEEE bits for floats (signed zero significant),
'nan' for any NaN (payloads are unspecified), or a trap. Direct Wasm must
equal Clang Wasm on every case; the interpreter must equal Clang Wasm too.

Run: python3 -m unittest tests.test_wasm_checked_numeric_differential -v
"""
import json
import math
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which('node')
CLANG = shutil.which('clang')

INTEGERS = ('i32', 'i64', 'u8', 'u32', 'u64', 'usize', 'i8', 'i16', 'u16')
FLOATS = ('f32', 'f64')
TYPES = INTEGERS + FLOATS
ARITHMETIC = (('add', '+'), ('sub', '-'), ('mul', '*'), ('div', '/'), ('rem', '%'),
              ('and', '&'), ('or', '|'), ('xor', '^'))
FLOAT_ARITHMETIC = ARITHMETIC[:4]
SHIFTS = (('shl', '<<'), ('shr', '>>'))
COMPARISONS = (('eq', '=='), ('ne', '!='), ('lt', '<'), ('le', '<='), ('gt', '>'), ('ge', '>='))

# Calls one export per case. A trap ends that instance; the next case gets a
# fresh one from the same compiled module. Inputs are strings so u64 survives.
RUNNER = r'''
import {readFile} from 'node:fs/promises';
const {instantiate} = await import(process.argv[1]);
const directory = process.argv[2];
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const cases = JSON.parse(Buffer.concat(chunks).toString('utf8'));
const bytes = await readFile(directory + '/module.wasm');
if (!WebAssembly.validate(bytes)) throw new Error('invalid Wasm binary');
const module = new WebAssembly.Module(bytes);
const manifest = JSON.parse(await readFile(directory + '/module.json', 'utf8'));
function normalize(value, type) {
  if (type === 'f32' || type === 'f64') {
    if (Number.isNaN(value)) return 'nan';
    const view = new DataView(new ArrayBuffer(type === 'f32' ? 4 : 8));
    if (type === 'f32') view.setFloat32(0, value); else view.setFloat64(0, value);
    return Array.from(new Uint8Array(view.buffer), x => x.toString(16).padStart(2, '0')).join('');
  }
  if (type === 'u64' || type === 'usize') return String(BigInt.asUintN(64, value));
  if (type === 'u32') return String(value >>> 0);
  return String(value);
}
let instance = null, output = [];
const results = [];
// Printed text is compared as whitespace-separated tokens, and only when present.
const record = result => {
  const tokens = output.join('').split(/\s+/).filter(Boolean);
  if (tokens.length) result.output = tokens;
  output = [];
  results.push(result);
};
for (const [name, args] of cases) {
  const spec = manifest[name];
  if (!spec) throw new Error('missing export: ' + name);
  instance ??= await instantiate(module, text => output.push(String(text)));
  const values = args.map((value, i) => ['i64', 'u64', 'usize'].includes(spec.params[i])
    ? BigInt(value) : Number(value));
  try { record({value: normalize(instance.exports[spec.symbol](...values), spec.return)}); }
  catch (error) {
    if (!(error instanceof WebAssembly.RuntimeError)) throw error;
    record({trap: true});
    instance = null;
  }
}
console.log(JSON.stringify(results));
'''


def bounds(ty):
    bits = 64 if ty == 'usize' else int(ty[1:])
    if ty.startswith('i'):
        return bits, -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    return bits, 0, (1 << bits) - 1


def f32(value):
    try:
        return struct.unpack('<f', struct.pack('<f', value))[0]
    except OverflowError:
        return math.copysign(math.inf, value)


def f32_step(value, direction):
    """Adjacent finite f32 in direction +1/-1 from an f32-representable value."""
    if value == 0:
        return direction * 1.401298464324817e-45
    bits = struct.unpack('<I', struct.pack('<f', value))[0]
    bits += direction if value > 0 else -direction
    return struct.unpack('<f', struct.pack('<I', bits))[0]


def integer_operands(ty):
    bits, lo, hi = bounds(ty)
    values = {lo, lo + 1, hi, hi - 1, 0, 1, 2, -1, -2}
    for k in (bits // 2 - 1, bits // 2, bits - 2, bits - 1):
        for v in ((1 << k) - 1, 1 << k, (1 << k) + 1):
            values.update((v, -v))
    return sorted(v for v in values if lo <= v <= hi)


def shift_counts(ty):
    bits, lo, hi = bounds(ty)
    counts = {0, 1, bits - 1, bits, bits + 1, 2 * bits, hi, -1, lo}
    return sorted(v for v in counts if lo <= v <= hi)


def float_operands(ty):
    if ty == 'f32':
        finite = (3.4028234663852886e38, 1.1754943508222875e-38, 1.401298464324817e-45)
    else:
        finite = (1.7976931348623157e308, 2.2250738585072014e-308, 5e-324)
    values = [0.0, -0.0, 1.0, -1.0, 0.5, 1.5, -2.5, 3.0, finite[0], -finite[0],
              finite[1], finite[2], math.inf, -math.inf, math.nan]
    return values


def float_cast_sources(ty):
    values = list(float_operands(ty)) + [-0.99, 0.99, 255.5]
    for target in INTEGERS:
        _, lo, hi = bounds(target)
        for edge in (float(lo), float(hi + 1)):
            if ty == 'f32':
                edge = f32(edge)
                values += [edge, f32_step(edge, -1), f32_step(edge, 1)]
            else:
                values += [edge, math.nextafter(edge, -math.inf), math.nextafter(edge, math.inf)]
    if ty == 'f32':
        values = [f32(v) for v in values]
    return unique_floats(values)


def unique_floats(values):
    seen, result = set(), []
    for v in values:
        key = 'nan' if math.isnan(v) else struct.pack('<d', v)
        if key not in seen:
            seen.add(key)
            result.append(v)
    return result


def js_number(value):
    if isinstance(value, float):
        if math.isnan(value):
            return 'NaN'
        if math.isinf(value):
            return 'Infinity' if value > 0 else '-Infinity'
        return repr(value)
    return str(value)


def enumerate_program():
    """Return (source, cases); a case is (group, export, params, args)."""
    functions, cases = [], []

    def define(name, params, result, body):
        signature = ', '.join(f'{p}: {t}' for p, t in zip('ab', params))
        functions.append(f'export extern "C" fn {name}({signature}) -> {result} {{ return {body} }}')
        return name

    for ty in INTEGERS:
        values = integer_operands(ty)
        for label, op in ARITHMETIC + COMPARISONS:
            result = 'bool' if (label, op) in COMPARISONS else ty
            name = define(f'{label}_{ty}', (ty, ty), result, f'a {op} b')
            cases += [(f'{label} {ty}', name, (ty, ty), (a, b)) for a in values for b in values]
        for label, op in SHIFTS:
            name = define(f'{label}_{ty}', (ty, ty), ty, f'a {op} b')
            cases += [(f'{label} {ty}', name, (ty, ty), (a, b))
                      for a in values for b in shift_counts(ty)]
        name = define(f'neg_{ty}', (ty,), ty, '-a')
        cases += [(f'neg {ty}', name, (ty,), (a,)) for a in values]
    for ty in FLOATS:
        values = [f32(v) for v in float_operands(ty)] if ty == 'f32' else float_operands(ty)
        for label, op in FLOAT_ARITHMETIC + COMPARISONS:
            result = 'bool' if (label, op) in COMPARISONS else ty
            name = define(f'{label}_{ty}', (ty, ty), result, f'a {op} b')
            cases += [(f'{label} {ty}', name, (ty, ty), (a, b)) for a in values for b in values]
        name = define(f'neg_{ty}', (ty,), ty, '-a')
        cases += [(f'neg {ty}', name, (ty,), (a,)) for a in values]
        body = 'sqrt(a)' if ty == 'f64' else 'sqrt(a as f64) as f32'
        name = define(f'sqrt_{ty}', (ty,), ty, body)
        cases += [(f'sqrt {ty}', name, (ty,), (a,)) for a in values]
    for source in TYPES:
        if source in FLOATS:
            values = float_cast_sources(source)
        else:
            values = integer_operands(source)
        for target in TYPES:
            name = define(f'cast_{source}_{target}', (source,), target, f'a as {target}')
            extra = []
            if source in INTEGERS and target in INTEGERS:
                _, lo, hi = bounds(source)
                _, tlo, thi = bounds(target)
                extra = [v for v in (tlo - 1, tlo, thi, thi + 1)
                         if lo <= v <= hi and v not in values]
            cases += [(f'cast {source}->{target}', name, (source,), (v,))
                      for v in values + sorted(extra)]
    return '\n'.join(functions), cases


def float_outcome(value, ty):
    if math.isnan(value):
        return 'nan'
    if ty == 'f32':
        return struct.pack('>f', f32(value)).hex()
    return struct.pack('>d', value).hex()


def execute_differential(source, cases):
    """Build source with both Wasm emitters and run cases; return (typed IR, direct, clang)."""
    from crank_lang.backends.c.backend import build as clang_build
    from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics:
        raise AssertionError('\n'.join(d.message for d in diagnostics))
    calls = json.dumps([(name, [js_number(a) for a in args]) for _, name, _, args in cases])
    with tempfile.TemporaryDirectory() as temp:
        direct, clang = Path(temp, 'direct'), Path(temp, 'clang')
        direct_build(checker, direct)
        clang_build(checker, clang, target='wasm')
        runs = [subprocess.Popen(
            [NODE, '--input-type=module', '-e', RUNNER,
             (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), str(directory)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for directory in (direct, clang)]
        outputs = [run.communicate(calls, timeout=120) for run in runs]
    for run, (stdout, stderr) in zip(runs, outputs):
        if run.returncode:
            raise AssertionError(stderr)
    direct_results, clang_results = (json.loads(stdout) for stdout, _ in outputs)
    return lower(checker), direct_results, clang_results


def interpret(typed, cases):
    """Run cases in the interpreter, normalized like the Wasm runner."""
    printed = []
    vm = Interpreter(typed, output=printed.append, limit=10000)
    outcomes = []
    for _, name, _, args in cases:
        fn = typed.functions[name]
        bindings = {p.value: Cell(a) for p, a in zip(fn.attrs['params'], args, strict=True)}
        vm.steps = 0
        try:
            value = vm.invoke(fn, bindings)
            result = fn.attrs['return'].name
            if result in FLOATS:
                outcome = {'value': float_outcome(value, result)}
            else:
                outcome = {'value': str(int(value))}
        except Fault as fault:
            if not fault.diagnostic.code.startswith('R'):
                raise
            outcome = {'trap': True}
        if vm.depth:
            raise AssertionError(f'interpreter depth leaked after {name}')
        tokens = ''.join(str(text) + '\n' for text in printed).split()
        printed.clear()
        if tokens:
            outcome['output'] = tokens
        outcomes.append(outcome)
    return outcomes


def assert_same(test, cases, expected, actual, label):
    test.assertEqual(len(actual), len(cases))
    mismatches = [(group, args, want, got)
                  for (group, _, _, args), want, got in zip(cases, expected, actual)
                  if want != got]
    test.assertEqual(mismatches[:20], [], f'{len(mismatches)} {label} mismatches')


@unittest.skipUnless(NODE and CLANG, 'Node and Clang are required for Wasm differential execution')
class CheckedNumericDifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source, cls.cases = enumerate_program()
        cls.typed, cls.direct, cls.clang = execute_differential(source, cls.cases)

    def interpret(self):
        return interpret(self.typed, self.cases)

    def assert_same(self, actual, label):
        assert_same(self, self.cases, self.clang, actual, label)

    def test_direct_wasm_matches_clang_wasm(self):
        self.assert_same(self.direct, 'direct-vs-clang')

    def test_interpreter_matches_clang_wasm(self):
        self.assert_same(self.interpret(), 'interpreter-vs-clang')

    def test_enumeration_covers_every_type_operator_and_outcome(self):
        groups = {}
        for (group, *_), outcome in zip(self.cases, self.clang):
            groups.setdefault(group, set()).add('trap' if 'trap' in outcome else 'value')
        expected = {f'{label} {ty}' for ty in INTEGERS
                    for label, _ in ARITHMETIC + SHIFTS + COMPARISONS + (('neg', '-'),)}
        expected |= {f'{label} {ty}' for ty in FLOATS
                     for label, _ in FLOAT_ARITHMETIC + COMPARISONS + (('neg', '-'), ('sqrt', ''))}
        expected |= {f'cast {s}->{t}' for s in TYPES for t in TYPES}
        self.assertEqual(set(groups), expected)
        # Every checked integer operation must observe both outcomes, so a
        # gate that silently stopped trapping (or always trapped) is caught.
        trapping = [f'{label} {ty}' for ty in INTEGERS
                    for label in ('add', 'sub', 'mul', 'div', 'rem', 'shl', 'shr', 'neg')]
        trapping += ['sqrt f64', 'sqrt f32']
        for group in trapping:
            self.assertEqual(groups[group], {'trap', 'value'}, group)
        # And the counterparts that can never trap do not. Float division is
        # IEEE 754: a zero divisor gives an infinity or NaN.
        for ty in FLOATS:
            self.assertEqual(groups[f'div {ty}'], {'value'}, ty)
        for ty in INTEGERS:
            for label, _ in (('and', ''), ('or', ''), ('xor', '')) + COMPARISONS:
                self.assertEqual(groups[f'{label} {ty}'], {'value'}, (label, ty))
        # Each enumerated case is a distinct call.
        def calls(cases):
            return [(name, tuple(js_number(a) for a in args)) for _, name, _, args in cases]
        self.assertEqual(len(calls(self.cases)), len(set(calls(self.cases))))
        self.assertEqual(calls(enumerate_program()[1]), calls(self.cases))


if __name__ == '__main__':
    unittest.main()
