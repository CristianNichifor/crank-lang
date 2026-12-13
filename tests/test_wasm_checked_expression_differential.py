"""Differential checked numerics with literal operands and compound expressions.

Companion to test_wasm_checked_numeric_differential (shared runner and
normalization): Direct Wasm must equal Clang Wasm and the interpreter on
every case, including printed output before a trap. Enumeration is
deterministic:

Literal operands, per integer type: every arithmetic operator with a source
literal L in {MIN, MAX, 0, 1, 2, -1 when signed} on the left and on the
right of a parameter, comparisons against literal MIN/MAX, shifts by literal
counts {0, 1, w-1, w, w+1, 2w, MAX, -1 when signed} (the in-range ones take
the inline literal-shift path, the rest the checked helper) and literal
left operands {1, MAX, -1, MIN} shifted by parameter counts. Parameters take
the operand set above. Floats add division by literal +-0.0, multiplication
by -0.0, literal overflow to infinity and literal NaN-producing forms.

Compound expressions: the fixed list in COMPOUND, each run on the full
cartesian product of a small per-type argument set (COMPOUND_ARGS). Calls
to say(tag, v) print tag before returning v, so the printed prefix before a
trap identifies which operand was evaluated, in order, up to the first
trapping operation. first/second counters through mut parameters expose
the evaluation order of non-trapping operands in the returned value.

Run: python3 -m unittest tests.test_wasm_checked_expression_differential -v
"""
import itertools
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wasm_checked_numeric_differential import (  # noqa: E402
    ARITHMETIC, CLANG, COMPARISONS, FLOATS, INTEGERS, NODE, SHIFTS, assert_same, bounds,
    execute_differential, f32, float_operands, integer_operands, interpret, js_number,
    shift_counts)

COMPOUND_PRELUDE = '''
fn say(tag: i32, v: i32) -> i32 using IO { print(tag) return v }
fn say64(tag: i32, v: i64) -> i64 using IO { print(tag) return v }
fn first(t: mut i32, v: i32) -> i32 { t = t * 3 + 1 return v }
fn second(t: mut i32, v: i32) -> i32 { t = t * 3 + 2 return v }
fn add3(x: i64, y: i64, z: i64) -> i64 { return x + y + z }
fn narrow(x: i64) -> i32 { return x as i32 }
'''

COMPOUND_ARGS = {
    'i32': [-2147483648, -2, -1, 0, 1, 3, 2147483647],
    'i64': [-9223372036854775808, -1, 0, 2, 3037000500, 9223372036854775807],
    'u8': [0, 1, 127, 128, 255],
    'u64': [0, 1, 9223372036854775808, 18446744073709551615],
}

# (name, parameters, result, body). Bodies are statement lists.
COMPOUND = (
    ('sum_product', 'a: i32, b: i32, c: i32, d: i32', 'i32', 'return (a + b) * (c - d)'),
    ('traced_operands', 'a: i32, b: i32, c: i32, d: i32', 'i32',
     'mut r: i32 = 0 with IO = stdio(host) { r = (say(1, a) + b) * (say(2, c) - d) } return r'),
    ('traced_arguments', 'a: i32, b: i32', 'i32',
     'mut r: i32 = 0 with IO = stdio(host) { r = say(1, a + b) / say(2, a - b) } return r'),
    ('mixed_widths', 'a: i32, b: u8, c: i64', 'i64',
     'return (a as i64) * c + (b as i64) - ((b << 1) as i64)'),
    ('cast_inside', 'a: i64, b: i32', 'i32', 'return (a as i32) + b * 2'),
    ('unsigned_cast_inside', 'a: u64, b: u8', 'u8', 'return ((a / 2) as u8) - b'),
    ('compare_checked', 'a: i32, b: i32, c: i32', 'bool', 'return a * b < c - a'),
    ('compare_mixed', 'a: u8, b: i64', 'bool', 'return ((a + 1) as i64) >= b * 2'),
    ('shift_product', 'a: i64, b: i64', 'i64', 'return (a * b) << 1'),
    ('shift_dynamic_product', 'a: i32, b: i32, c: i32', 'i32', 'return (a * b) >> c'),
    ('product_of_shifts', 'a: i64, b: i64', 'i64', 'return (a << 2) * (b >> 1)'),
    ('and_guard', 'a: i32, b: i32', 'bool', 'return b != 0 and a / b > 0'),
    ('or_guard', 'a: i32, b: i32', 'bool', 'return b == 0 or a % b == 0'),
    ('and_guards_overflow', 'a: i32, b: i32', 'bool', 'return a < 0 and a - b < 0'),
    ('or_guards_overflow', 'a: i32, b: i32', 'bool', 'return a > 0 or a * b > 0'),
    ('traced_and', 'a: i32, b: i32', 'bool',
     'mut r = false with IO = stdio(host) { r = say(1, a) > 0 and say(2, a + b) > 0 } return r'),
    ('call_arguments', 'a: i64, b: i64', 'i64', 'return add3(a + b, a * b, a - b)'),
    ('traced_call_arguments', 'a: i64, b: i64', 'i64',
     'mut r: i64 = 0 with IO = stdio(host) { r = add3(say64(1, a) + b, say64(2, a) * b, say64(3, a) - b) } return r'),
    ('nested_calls', 'a: i64, b: i32', 'i32', 'return narrow(a * 2) + narrow((b as i64) - 1)'),
    ('loop_condition', 'n: i32, step: i32', 'i32',
     'mut i: i32 = 0 mut acc: i32 = 0 while i * step < n { acc += i i += 1 if i > 40 { break } } return acc'),
    ('loop_body', 'start: u8, limit: u8', 'u8',
     'mut x = start while x < limit { x = x * 2 + 1 } return x'),
    ('compound_assignment', 'a: i32, b: i32, c: i32', 'i32',
     'mut x = a x += b x *= c x -= a return x'),
    ('negated_quotient', 'a: i32, b: i32, c: i32', 'i32', 'return -(a / b) % c'),
    ('counter_order', 'a: i32, b: i32', 'i64',
     'mut t: i32 = 0 let r = first(mut t, a) - second(mut t, b) return (r as i64) * 100 + (t as i64)'),
    ('counter_order_call', 'a: i32, b: i32', 'i32',
     'mut t: i32 = 0 let r = first(mut t, a) * 0 + second(mut t, b) * 0 + first(mut t, a + b) return r * 0 + t'),
    ('float_in_integer', 'a: i32, b: i32', 'i32', 'return ((a as f64) / (b as f64)) as i32'),
    ('unsigned_chain', 'a: u64, b: u64, c: u64', 'u64', 'return (a - b) / (c + 1)'),
)


def literal_text(value):
    if isinstance(value, float):
        if math.isinf(value):
            return '1e39' if value > 0 else '-1e39'
        return repr(value)
    return str(value)


def literal_operands(ty):
    _, lo, hi = bounds(ty)
    return sorted({lo, hi, 0, 1, 2} | ({-1} if lo < 0 else set()))


def literal_counts(ty):
    bits, lo, hi = bounds(ty)
    return sorted(v for v in {0, 1, bits - 1, bits, bits + 1, 2 * bits, hi, -1} if lo <= v <= hi)


def enumerate_compound_program():
    """Return (source, cases) for literal-operand and compound-expression exports."""
    functions, cases = [COMPOUND_PRELUDE], []

    def define(name, params, result, body, args):
        host = 'host: Host, ' if 'stdio(host)' in body else ''
        functions.append(f'export extern "C" fn {name}({host}{params}) -> {result} {{ {body} }}')
        cases.extend((name, name, None, tuple(a)) for a in args)

    for ty in INTEGERS:
        bits, lo, hi = bounds(ty)
        values = integer_operands(ty)
        for label, op in ARITHMETIC:
            for side in ('left', 'right'):
                for index, literal in enumerate(literal_operands(ty)):
                    if side == 'left' and literal < 0 and ty != 'i32':
                        # A negated literal on the left is not typed from
                        # the right operand; the checker rejects it.
                        continue
                    body = (f'return {literal} {op} a' if side == 'left'
                            else f'return a {op} {literal}')
                    define(f'lit_{label}_{side}{index}_{ty}', f'a: {ty}', ty, body,
                           [(v,) for v in values])
        for label, op in COMPARISONS:
            for index, literal in enumerate((lo, hi)):
                define(f'lit_{label}{index}_{ty}', f'a: {ty}', 'bool', f'return a {op} {literal}',
                       [(v,) for v in values])
        for label, op in SHIFTS:
            for index, count in enumerate(literal_counts(ty)):
                define(f'lit_{label}_count{index}_{ty}', f'a: {ty}', ty, f'return a {op} {count}',
                       [(v,) for v in values])
            for index, literal in enumerate(sorted({1, hi, lo} | ({-1} if lo < 0 else set()))):
                if literal < 0 and ty != 'i32':
                    continue
                define(f'lit_{label}_value{index}_{ty}', f'b: {ty}', ty, f'return {literal} {op} b',
                       [(c,) for c in shift_counts(ty)])
    for ty in FLOATS:
        values = [f32(v) for v in float_operands(ty)] if ty == 'f32' else float_operands(ty)
        bodies = ['a / 0.0', 'a / -0.0', '0.0 / a', 'a * -0.0', 'a + -0.0', 'a + 0.0',
                  'a - -0.0', 'a * 1e39', '1e39 - a', 'a * 2.0 < 1e39', '-(a * 0.5)']
        for index, body in enumerate(bodies):
            result = 'bool' if '<' in body else ty
            define(f'lit_float{index}_{ty}', f'a: {ty}', result, f'return {body}',
                   [(v,) for v in values])
    for name, params, result, body in COMPOUND:
        types = [p.split(':')[1].strip() for p in params.split(',')]
        define(f'compound_{name}', params, result, body,
               itertools.product(*(COMPOUND_ARGS[t] for t in types)))
    return '\n'.join(functions), cases


@unittest.skipUnless(NODE and CLANG, 'Node and Clang are required for Wasm differential execution')
class CheckedLiteralAndCompoundDifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source, cls.cases = enumerate_compound_program()
        cls.typed, cls.direct, cls.clang = execute_differential(source, cls.cases)

    def test_direct_wasm_matches_clang_wasm(self):
        assert_same(self, self.cases, self.clang, self.direct, 'direct-vs-clang')

    def test_interpreter_matches_clang_wasm(self):
        assert_same(self, self.cases, self.clang, interpret(self.typed, self.cases),
                    'interpreter-vs-clang')

    def test_enumeration_observes_traps_order_and_effects(self):
        outcomes = {}
        for (_, name, _, _), outcome in zip(self.cases, self.clang):
            outcomes.setdefault(name, []).append(outcome)

        def kinds(name):
            return {'trap' if 'trap' in o else 'value' for o in outcomes[name]}

        for ty in INTEGERS:
            bits, lo, hi = bounds(ty)
            # In-range literal counts (inline path) return values for some
            # operands; width-or-more and negative counts always trap.
            for label, _ in SHIFTS:
                for index, count in enumerate(literal_counts(ty)):
                    want = {'value'} if 0 <= count < bits else {'trap'}
                    if label == 'shl' and 0 < count < bits:
                        want = {'trap', 'value'}
                    self.assertEqual(kinds(f'lit_{label}_count{index}_{ty}'), want, (label, count))
            literals = literal_operands(ty)
            self.assertEqual(kinds(f'lit_div_right{literals.index(0)}_{ty}'), {'trap'})
            self.assertEqual(kinds(f'lit_div_left{literals.index(hi)}_{ty}'), {'trap', 'value'})
            self.assertEqual(kinds(f'lit_add_right{literals.index(hi)}_{ty}'), {'trap', 'value'})
            self.assertEqual(kinds(f'lit_sub_left{literals.index(0)}_{ty}'),
                             {'trap', 'value'})
        for name, *_ in COMPOUND:
            want = {'value'} if name == 'or_guard' else {'trap', 'value'}
            self.assertEqual(kinds(f'compound_{name}'), want, name)
        # Short-circuit guards skip the would-trap right operand.
        guards = {'compound_and_guard': lambda a, b: b == 0,
                  'compound_and_guards_overflow': lambda a, b: a >= 0,
                  'compound_or_guards_overflow': lambda a, b: a > 0,
                  'compound_traced_and': lambda a, b: a <= 0}
        for (_, name, _, args), outcome in zip(self.cases, self.clang):
            if name in guards and guards[name](*args):
                self.assertIn('value', outcome, (name, args))
        traced = outcomes['compound_traced_operands']
        prefixes = {tuple(o.get('output', ())) for o in traced if 'trap' in o}
        # Left trapping first (only "1" printed) and left done, right trapping ("1 2").
        self.assertEqual(prefixes, {('1',), ('1', '2')})
        order = {o['value'] for o in outcomes['compound_counter_order'] if 'value' in o}
        # first then second leaves t = (0*3+1)*3+2 = 5; the reverse order leaves 7.
        self.assertTrue(order and all((int(v) - 5) % 100 == 0 for v in order), order)
        calls = [(name, tuple(js_number(a) for a in args)) for _, name, _, args in self.cases]
        self.assertEqual(len(calls), len(set(calls)))


if __name__ == '__main__':
    unittest.main()
