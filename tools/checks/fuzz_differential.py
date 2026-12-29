"""Seeded differential fuzzer for small well-typed Crank programs.

Each seed generates one program (scalars, control flow, records, checked
arithmetic, fixed arrays and slice views) whose main prints intermediate
values. The program runs on the interpreter, native C, Clang Wasm and Direct
Wasm; the printed bytes and the outcome (success or trap) must agree.
Trap text and exit signals are not compared.

    python3 tools/checks/fuzz_differential.py --seeds 0:200 --jobs 2 [--release]
    python3 tools/checks/fuzz_differential.py --seed 17 --minimize --trials 8 --steps 100000
    python3 tools/checks/fuzz_differential.py --replay main.crk --input case.bin
    python3 tools/checks/fuzz_differential.py --replay main.crk --case finding.json
    python3 tools/checks/fuzz_differential.py --replay main.crk --input case.bin --mutations 16 --mutation-seed 7
    python3 tools/checks/fuzz_differential.py --profile elision --seeds 0:100 --jobs 2
    python3 tools/checks/fuzz_differential.py --profile locals --seeds 0:100 --jobs 2
"""
import argparse
import base64
import io
import json
import time
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.integer_types import INTEGER_RANGES, INTEGER_TYPES

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STEPS = 200_000
MAX_TRIALS = 32
RECORD = 'type Rec { x: i32, y: i64, z: u8, a: i8, b: i16, c: u16 }'
ENUM = 'enum Op { Keep, Add(i32), Scale(i64), Mark(Rec) }'
# A fallible helper (fail/try) and its caller, called from main through catch.
FALLIBLE = '''error Failure { OverLimit = "over limit" }
fn check(value: i32, limit: i32) -> Failure!i32 {
    if value > limit { fail Failure.OverLimit }
    return value
}
fn checked_pair(a: i32, b: i32) -> Failure!i64 {
    let first = try check(a, 100)
    let second = try check(b, first)
    return (first as i64) + (second as i64)
}'''
FIELDS = {'x': 'i32', 'y': 'i64', 'z': 'u8', 'a': 'i8', 'b': 'i16', 'c': 'u16'}
ARRAY_LEN = 4
# The types programs compute in, with operand masks that keep checked arithmetic
# in range: sums and differences under the first mask, and products under the
# second, cannot overflow, so most programs run to the end. The order is part of
# what a seed means.
MASKS = {'i32': (0xFFFF, 0x7FFF), 'i64': (0xFFFFFFF, 0x7FFFFFFF), 'u8': (63, 15), 'u64': (0xFFFFFFF, 0x7FFFFFFF),
         'i8': (63, 7), 'i16': (0x3FFF, 127), 'u16': (0x7FFF, 255)}
INTS = tuple(MASKS)
SAFE = 0.96  # chance that an arithmetic, cast, shift or index site is bounded


class Gen:
    """Typed expression and statement generator over a lexical environment."""

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.seed = seed
        self.counter = 0
        self.helpers = []  # (name, params[(name, type)], return type)

    def fresh(self, prefix):
        self.counter += 1
        return f'{prefix}{self.counter}'

    def literal(self, ty):
        r = self.rng
        if ty == 'bool':
            return r.choice(('true', 'false'))
        lo, hi = INTEGER_RANGES[ty]
        roll = r.random()
        if roll < 0.05:
            value = r.choice((lo, hi, lo + 1, hi - 1))
        elif roll < 0.8:
            value = r.randint(max(lo, -9), min(hi, 9))
        else:
            value = r.randint(max(lo, -1000), min(hi, 1000))
        # Negative literals are parenthesized so they never glue to operators.
        return f'({value})' if value < 0 else str(value)

    def variables(self, env, ty):
        return [name for name, t in env.items() if t == ty]

    def expr(self, env, ty, depth):
        r = self.rng
        names = self.variables(env, ty)
        if depth <= 0 or r.random() < 0.25:
            if names and r.random() < 0.7:
                return r.choice(names)
            return self.literal(ty)
        if ty == 'bool':
            kind = r.choice(('cmp', 'cmp', 'logic', 'not'))
            if kind == 'cmp':
                operand = r.choice(INTS)
                op = r.choice(('==', '!=', '<', '<=', '>', '>='))
                return f'({self.operand(env, operand, depth - 1)} {op} {self.expr(env, operand, depth - 1)})'
            if kind == 'logic':
                return f'({self.expr(env, "bool", depth - 1)} {r.choice(("and", "or"))} {self.expr(env, "bool", depth - 1)})'
            return f'!({self.expr(env, "bool", depth - 1)})'
        kind = r.choices(('arith', 'bits', 'shift', 'cast', 'field', 'index', 'len', 'call', 'neg', 'catch'),
                         (6, 3, 1, 3, 2, 2, 1, 2, 1, 1))[0]
        if kind == 'arith':
            op = r.choices(('+', '-', '*', '/', '%'), (5, 4, 2, 1, 1))[0]
            return self.arith(self.operand(env, ty, depth - 1), op, self.expr(env, ty, depth - 1), ty)
        if kind == 'bits':
            op = r.choice(('&', '|', '^'))
            return f'({self.operand(env, ty, depth - 1)} {op} {self.expr(env, ty, depth - 1)})'
        if kind == 'shift':
            bits = INTEGER_TYPES[ty].bits
            left = self.operand(env, ty, depth - 1)
            op = r.choice(('<<', '>>'))
            if r.random() < SAFE:
                count = r.choice((0, 1, 2, 3))
                return f'(((15 as {ty}) & {left}) {op} {count})' if op == '<<' else f'({left} {op} {count})'
            count = r.choice((0, 1, 1, 3, 3, bits - 1, bits))
            return f'({left} {op} {count})'
        if kind == 'cast':
            source = r.choice([t for t in INTS if t != ty])
            if r.random() < SAFE:
                return f'(((127 as {source}) & {self.operand(env, source, depth - 1)}) as {ty})'
            return f'({self.operand(env, source, depth - 1)} as {ty})'
        if kind == 'field':
            records = self.variables(env, 'Rec')
            fields = [f for f, t in FIELDS.items() if t == ty]
            if records and fields:
                return f'{r.choice(records)}.{r.choice(fields)}'
        if kind == 'index' and ty == 'i32':
            arrays = self.variables(env, 'arr') + self.variables(env, 'slice')
            if arrays:
                name = r.choice(arrays)
                if env[name] == 'slice' and r.random() < SAFE:
                    return f'{name}[({self.index(env, depth - 1)} % {name}.len)]'
                return f'{name}[{self.index(env, depth - 1)}]'
        if kind == 'len' and ty == 'u64':
            arrays = self.variables(env, 'slice')
            if arrays:
                return f'({r.choice(arrays)}.len as u64)'
        if kind == 'call':
            candidates = [h for h in self.helpers if h[2] == ty]
            if candidates:
                name, params, _ = r.choice(candidates)
                args = ', '.join(self.argument(env, pty, depth - 1) for _, pty in params)
                if args is not None:
                    return f'{name}({args})'
        if kind == 'catch' and ty in ('i32', 'i64'):
            call = (f'check({self.expr(env, "i32", depth - 1)}, {self.expr(env, "i32", depth - 1)})' if ty == 'i32'
                    else f'checked_pair({self.expr(env, "i32", depth - 1)}, {self.expr(env, "i32", depth - 1)})')
            return f'({call} catch {self.literal(ty)})'
        if kind == 'neg' and INTEGER_TYPES[ty].signed:
            return f'-({self.operand(env, ty, depth - 1)})'
        return self.expr(env, ty, 0)

    def operand(self, env, ty, depth):
        """A left operand: never a bare literal, so literal typing stays contextual."""
        names = self.variables(env, ty)
        if depth <= 0 or self.rng.random() < 0.3:
            if names:
                return self.rng.choice(names)
            literal = self.literal(ty)
            while not -(1 << 31) <= int(literal.strip('()')) < (1 << 31):
                literal = self.literal(ty)  # cast operands start as i32 literals
            return f'({literal} as {ty})'
        text = self.expr(env, ty, depth)
        if text.lstrip('(-').split(')')[0].isdigit():
            return self.operand(env, ty, 0)
        return text

    def arith(self, left, op, right, ty):
        """A binary arithmetic expression, usually with operands bounded so it cannot trap."""
        if self.rng.random() >= SAFE:
            return f'({left} {op} {right})'
        # Masks lead as typed casts so a bare literal operand still types contextually.
        if op in ('/', '%'):
            return f'({left} {op} (((7 as {ty}) & {right}) + 1))'
        mask = MASKS[ty][op == '*']
        if op == '-' and not INTEGER_TYPES[ty].signed:
            return f'((({mask + 1} as {ty}) | {left}) - (({mask} as {ty}) & {right}))'
        return f'((({mask} as {ty}) & {left}) {op} (({mask} as {ty}) & {right}))'

    def index(self, env, depth):
        r = self.rng
        if r.random() < 0.6:
            return str(r.choice((0, 1, 2, 3) * 8 + (ARRAY_LEN,)))
        if r.random() < SAFE:
            return f'(((3 as i32) & {self.operand(env, "i32", depth)}) as usize)'
        return f'({self.operand(env, "i32", depth)} as usize)'

    def argument(self, env, ty, depth):
        if ty == 'Rec':
            records = self.variables(env, 'Rec')
            return self.rng.choice(records) if records else self.record(env, depth)
        if ty == 'slice':
            arrays = self.variables(env, 'arr') + self.variables(env, 'slice')
            if arrays:
                return self.rng.choice(arrays)
            return self.array(env, depth)
        return self.expr(env, ty, depth)

    def record(self, env, depth):
        return ('Rec { ' + ', '.join(f'{f}: {self.expr(env, t, depth)}' for f, t in FIELDS.items())
                + ' }')

    def array(self, env, depth):
        return f'[{ARRAY_LEN}]i32 {{' + ', '.join(self.expr(env, 'i32', depth) for _ in range(ARRAY_LEN)) + '}'

    def block(self, env, mutable, budget, depth, indent):
        """Return statement lines; env/mutable are copied so scopes stay lexical."""
        env, mutable = dict(env), dict(mutable)
        lines = []
        pad = '    ' * indent
        r = self.rng
        for _ in range(r.randint(1, budget)):
            kind = r.choices(('let', 'assign', 'if', 'while', 'for', 'field', 'store', 'slice', 'match'),
                             (4, 4, 2 if depth else 0, 1 if depth else 0, 1 if depth else 0, 2, 1, 1, 1))[0]
            if kind == 'let':
                ty = r.choice(INTS + ('bool',))
                name = self.fresh('v')
                keyword = r.choice(('let', 'mut'))
                lines.append(f'{pad}{keyword} {name}: {ty} = {self.expr(env, ty, 3)}')
                env[name] = ty
                if keyword == 'mut':
                    mutable[name] = None
            elif kind == 'assign':
                targets = [n for n in mutable if env[n] in INTS + ('bool',)]
                if not targets:
                    continue
                name = r.choice(targets)
                ty = env[name]
                op = '=' if ty == 'bool' else r.choice(('=', '+=', '-=', '*='))
                value = self.expr(env, ty, 2)
                if op != '=' and r.random() < SAFE:
                    value, op = self.arith(name, op[0], value, ty), '='
                lines.append(f'{pad}{name} {op} {value}')
            elif kind == 'if':
                lines.append(f'{pad}if {self.expr(env, "bool", 2)} {{')
                lines += self.block(env, mutable, 3, depth - 1, indent + 1)
                if r.random() < 0.5:
                    lines.append(f'{pad}}} else {{')
                    lines += self.block(env, mutable, 3, depth - 1, indent + 1)
                lines.append(f'{pad}}}')
            elif kind == 'while':
                counter = self.fresh('w')  # 'i' would mint i32 and i64
                lines.append(f'{pad}mut {counter}: i32 = 0')
                lines.append(f'{pad}while {counter} < {r.randint(1, 5)} {{')
                lines.append(f'{pad}    {counter} += 1')
                inner = dict(env); inner[counter] = 'i32'
                lines += self.block(inner, mutable, 3, depth - 1, indent + 1)
                if r.random() < 0.3:
                    lines.append(f'{pad}    if {self.expr(inner, "bool", 1)} {{ {r.choice(("break", "continue"))} }}')
                lines.append(f'{pad}}}')
            elif kind == 'for':
                arrays = [n for n in env if env[n] in ('arr', 'slice')]
                if not arrays:
                    continue
                source = r.choice(arrays)
                item = self.fresh('e')
                mutating = env[source] == 'arr' and source in mutable and r.random() < 0.4
                lines.append(f'{pad}for {"mut " if mutating else ""}{item} in {source} {{')
                inner = {k: v for k, v in env.items() if not (mutating and k == source)}
                inner[item] = 'i32'
                inner_mut = {n: None for n in mutable if n != source} | ({item: None} if mutating else {})
                lines += self.block(inner, inner_mut, 2, depth - 1, indent + 1)
                lines.append(f'{pad}}}')
            elif kind == 'field':
                records = [n for n in mutable if env[n] == 'Rec']
                if not records:
                    continue
                field = r.choice(tuple(FIELDS))
                op = r.choice(('=', '+=', '-='))
                target = f'{r.choice(records)}.{field}'
                value = self.expr(env, FIELDS[field], 2)
                if op != '=' and r.random() < SAFE:
                    value, op = self.arith(target, op[0], value, FIELDS[field]), '='
                lines.append(f'{pad}{target} {op} {value}')
            elif kind == 'store':
                arrays = [n for n in mutable if env[n] == 'arr']
                if not arrays:
                    continue
                lines.append(f'{pad}{r.choice(arrays)}[{self.index(env, 1)}] = {self.expr(env, "i32", 2)}')
            elif kind == 'match':
                variant = r.choice(('Keep', 'Add', 'Scale', 'Mark'))
                if variant == 'Add':
                    variant = f'Add({self.expr(env, "i32", 2)})'
                elif variant == 'Scale':
                    variant = f'Scale({self.expr(env, "i64", 2)})'
                elif variant == 'Mark':
                    variant = f'Mark({self.argument(env, "Rec", 1)})'
                name, a, b, c = self.fresh('op'), self.fresh('n'), self.fresh('k'), self.fresh('pm')
                lines.append(f'{pad}let {name} = Op.{variant}')
                lines.append(f'{pad}match {name} {{')
                lines.append(f'{pad}    Op.Keep {{ print(0) }}')
                lines.append(f'{pad}    Op.Add({a}) {{ print({a}) }}')
                lines.append(f'{pad}    Op.Scale({b}) {{ print({b}) }}')
                lines.append(f'{pad}    Op.Mark({c}) {{ print({c}.x) }}')
                lines.append(f'{pad}}}')
            elif kind == 'slice':
                arrays = [n for n in env if env[n] == 'arr' and n not in mutable]
                if not arrays:
                    continue
                if r.random() < SAFE:  # non-empty, so a wrapped index is in bounds
                    lo = r.randint(0, ARRAY_LEN - 1)
                    hi = r.randint(lo + 1, ARRAY_LEN)
                else:
                    lo = r.randint(0, ARRAY_LEN)
                    hi = r.randint(lo, ARRAY_LEN) if r.random() < 0.8 else ARRAY_LEN + 1
                name = self.fresh('s')
                lines.append(f'{pad}let {name} = {r.choice(arrays)}[{lo}..{hi}]')
                env[name] = 'slice'
        return lines

    def helper(self, index):
        r = self.rng
        params = [(f'p{k}', r.choice(INTS + ('bool', 'Rec', 'slice'))) for k in range(r.randint(1, 3))]
        ret = r.choice(INTS)
        env = dict(params)
        signature = ', '.join(f'{n}: {"[]i32" if t == "slice" else t}' for n, t in params)
        name = f'h{index}'
        lines = [f'fn {name}({signature}) -> {ret} {{']
        body_env = dict(env)
        mutable = {}  # ordered: r.choice must not depend on the hash seed
        if r.random() < 0.5:
            body_env['acc'] = ret
            mutable['acc'] = None
            lines.append(f'    mut acc: {ret} = {self.expr(env, ret, 1)}')
        lines += self.block(body_env, mutable, 5, 2, 1)
        lines.append(f'    return {self.expr(body_env | self._visible(lines, body_env), ret, 2)}')
        lines.append('}')
        self.helpers.append((name, params, ret))
        return lines

    def _visible(self, lines, env):
        return {}

    def trait_pair(self):
        """One trait, impls for two scalar types, and qualified and bounded calls."""
        r = random.Random(self.seed * 2654435761 + 17)  # own stream: earlier seeds keep their bodies
        out, calls = ['trait Mix { fn mix(self: Self, other: Self) -> Self }'], []
        for index, ty in enumerate(r.sample(INTS, 2)):
            op = r.choice('+*')
            mask = MASKS[ty][op != '+']
            a, b = (f'(self & {mask})', f'(other & {mask})') if r.random() < SAFE else ('self', 'other')
            out.append(f'impl Mix for {ty} {{ fn mix(self: {ty}, other: {ty}) -> {ty} {{ return {a} {op} {b} }} }}')
            hi = INTEGER_RANGES[ty][1]
            x, y = (hi if r.random() < 0.1 else r.randint(0, min(hi, 1000)) for _ in range(2))
            calls += [f'    let tm{index}: {ty} = {x}', f'    let tn{index}: {ty} = {y}',
                      f'    print(Mix.mix(tm{index}, tn{index}))', f'    print(Mix.mix(tn{index}, tm{index}))',
                      f'    print(mixed({ty}, tm{index}, tn{index}))']
        out.append('fn mixed(comptime T: Type, a: T, b: T) -> T where T: Mix { return Mix.mix(a, b) }')
        return out, calls

    def program(self):
        r = self.rng
        out = [RECORD, ENUM, FALLIBLE]
        for index in range(r.randint(1, 4)):
            out += self.helper(index)
        env, mutable = {}, {}
        main = ['fn main() {']
        main.append(f'    mut rec = {self.record(env, 1)}')
        main.append(f'    mut arr = {self.array(env, 1)}')
        main.append(f'    let fixed = {self.array(env, 1)}')
        env.update(rec='Rec', arr='arr', fixed='arr')
        mutable.update(rec=None, arr=None)
        for _ in range(r.randint(3, 7)):
            body = self.block(env, mutable, 3, 2, 1)
            main += body
            for line in body:  # top-level bindings stay visible
                parts = line.split()
                if len(parts) > 2 and parts[0] in ('let', 'mut') and not line.startswith('        '):
                    name = parts[1].rstrip(':')
                    if parts[2] == '=':
                        env[name] = 'Op' if parts[3].startswith('Op.') else 'slice'
                    else:
                        env[name] = parts[2]
                        if parts[0] == 'mut':
                            mutable[name] = None
            ty = r.choice(INTS + ('bool',))
            main.append(f'    print({self.operand(env, ty, 3) if ty != "bool" else self.expr(env, ty, 3)})')
        traits, calls = self.trait_pair()
        out += traits
        main += calls
        main.append('    print(rec.x) print(rec.y) print(rec.z) print(rec.a) print(rec.b) print(rec.c)')
        main.append('    for item in arr { print(item) }')
        main.append('}')
        return '\n'.join(out + main) + '\n'


def generate(seed):
    return Gen(seed).program()


# --- Elision-biased programs ------------------------------------------------
# Each block targets one rule that lets a backend drop a check, and feeds it
# values at the edge of what the rule proves: the last value that fits and the
# first that does not. A wrong elision then prints a wrapped value or skips a
# trap on some backend, which the four-way comparison reports.
LIMITS = {name: INTEGER_RANGES[name] for name in INTS}


def _lit(value):
    return f'({value})' if value < 0 else str(value)


WIDE_UNSIGNED = tuple(name for name, row in INTEGER_TYPES.items() if not row.signed and row.bits >= 32)


class ElisionGen:
    """Programs at the boundary of each check-elision rule."""

    RULES = ('range_add', 'range_mul', 'range_sub', 'cast_guard', 'cast_widen', 'index_step',
             'accumulator', 'call_count', 'compared_sum', 'short_shift')

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.counter = 0
        self.helpers = []
        self.lets = []
        self.calls = []  # (traps, statement); main runs trapping ones last

    def fresh(self, prefix):
        self.counter += 1
        return f'{prefix}{self.counter}'

    def edge(self):
        """-1, 0 or +1 around a proven boundary, biased toward the boundary itself."""
        return self.rng.choice((-1, 0, 0, 1))

    def guard(self, name, ty):
        """A guard narrowing `name` to [low, high] (learn_range), near the type limits."""
        r = self.rng
        lo, hi = LIMITS[ty]
        low = r.choice((lo, lo + 1, -1000, -1, 0, 1)) if lo < 0 else r.choice((0, 1, 2))
        high = r.choice((hi, hi - 1, 1000, 255, 256, 127, 65535))
        if high <= low:
            high = low + 7
        return low, high, f'    if {name} < {_lit(low)} or {name} > {_lit(high)} {{ return 0 }}'

    def probes(self, low, high, ty):
        lo, hi = LIMITS[ty]
        values = {low, high, low + 1, high - 1, 0, 1, -1}
        return sorted(v for v in values if max(lo, low - 1) <= v <= min(hi, high + 1))

    def range_op(self, op):
        """x op k after a guard: k is the largest constant the range proof accepts, +-1."""
        r = self.rng
        ty = r.choice(('i32', 'i64'))
        lo, hi = LIMITS[ty]
        name = self.fresh('rg')
        low, high, guard = self.guard('x', ty)
        if op == '+':
            k = hi - high + self.edge()
            k = min(max(k, lo), hi)
        elif op == '-':
            # x - k >= lo needs k <= low - lo; x - k <= hi needs k >= high - hi.
            k = (low - lo if r.random() < 0.5 else high - hi) + self.edge()
            k = min(max(k, lo), hi)
        else:
            bound = max(abs(low), abs(high), 1)
            k = hi // bound + self.edge()
            k = min(max(k, 1), hi)
        self.helpers += [f'fn {name}(x: {ty}) -> {ty} {{', guard,
                         f'    let k: {ty} = {_lit(k)}', f'    return x {op} k', '}']
        # A second shape: the constant as a literal operand, so exact() sees it.
        lit = self.fresh('rl')
        self.helpers += [f'fn {lit}(x: {ty}) -> {ty} {{', guard, f'    return x {op} {_lit(k)}', '}']
        apply = {'+': lambda x: x + k, '-': lambda x: x - k, '*': lambda x: x * k}[op]
        for value in self.probes(low, high, ty):
            traps = low <= value <= high and not lo <= apply(value) <= hi
            self.calls.append((traps, f'    print({name}({_lit(value)}))'))
            self.calls.append((traps, f'    print({lit}({_lit(value)}))'))

    def cast_guard(self):
        """A narrowing cast after a guard; the cast check is dropped only when the guard proves it."""
        r = self.rng
        source = r.choice([t for t in INTS if t != 'u8'])
        target = r.choice([t for t in ('u8', 'i32', 'u64', 'i64') if t != source])
        tlo, thi = LIMITS[target]
        slo, shi = LIMITS[source]
        low = max(slo, tlo + r.choice((-1, 0, 0, 1)))
        high = min(shi, thi + r.choice((-1, 0, 0, 1)))
        if high <= low:
            return
        name = self.fresh('cg')
        self.helpers += [f'fn {name}(x: {source}) -> {target} {{',
                         f'    if x < {_lit(low)} or x > {_lit(high)} {{ return 0 }}',
                         f'    return x as {target}', '}']
        for value in self.probes(low, high, source):
            traps = low <= value <= high and not tlo <= value <= thi
            self.calls.append((traps, f'    print({name}({_lit(value)}))'))

    def cast_widen(self):
        """Mask or narrow-source ranges (value_range) feeding casts and arithmetic."""
        r = self.rng
        mask = r.choice((0x7F, 0xFF, 0x7FFF, 0xFFFF, 0x7FFFFFFF))
        name = self.fresh('cw')
        # (x & mask) as i32 lies in [0, mask]; times k fits exactly when k <= i32 max // mask.
        k = ((1 << 31) - 1) // mask + self.edge()
        k = max(k, 1)
        kb = ((1 << 31) - 1) // 255 + self.edge()
        self.helpers += [f'fn {name}(x: i64, b: u8) -> i32 {{',
                         f'    let m = ((x & {mask}) as i32) * {k}',
                         f'    let w = (b as i32) * {kb}',
                         '    return m + (w & 1)', '}']
        for x in (mask, mask - 1, (1 << 62) | mask, 0, -1):
            b = r.choice((255, 254, 0))
            traps = (x & mask) * k >= 1 << 31 or b * kb >= 1 << 31 or (x & mask) * k + ((b * kb) & 1) >= 1 << 31
            self.calls.append((traps, f'    print({name}({_lit(x)}, {b}))'))

    def index_step(self):
        """while i + k < s.len { s[i + j]; i += step }: index facts and exact steps."""
        r = self.rng
        k = r.randint(0, 3)
        j = k + r.choice((-1, 0, 0, 1)) if k else r.choice((0, 0, 1))
        step = max(1, k + 1 + r.choice((-1, 0, 0, 1)))
        name = self.fresh('ix')
        self.helpers += [f'fn {name}(s: []i32) -> i64 {{', '    mut total: i64 = 0', '    mut i: usize = 0',
                         f'    while i + {k} < s.len {{',
                         f'        total = total * 3 + (s[i + {j}] as i64)',
                         f'        i += {step}', '    }', '    return total', '}']
        length = r.randint(1, 7)
        values = ', '.join(str(r.randint(-9, 9)) for _ in range(length))
        array = self.fresh('ia')
        self.lets.append(f'    let {array} = [{length}]i32 {{{values}}}')
        traps = j > k  # s[i + j] may pass the end that i + k < s.len guards
        self.calls.append((traps, f'    print({name}({array}))'))
        lo = r.randint(0, length - 1)
        self.calls.append((traps, f'    print({name}({array}[{lo}..{length}]))'))

    def accumulator(self):
        """for b in s[0..s.len] { sum += b as T }: the entry test len <= (max - sum) / 255.

        Native drops the add checks only for a slice-expression loop; the plain
        `for b in s` shape stays checked and serves as the control.
        """
        r = self.rng
        wide = r.choice(('u64', 'u32'))
        narrow = 'u8'
        top = (1 << (64 if wide == 'u64' else 32)) - 1
        length = r.randint(1, 6)
        values = [r.choice((255, 255, 254, 0, 1)) for _ in range(length)]
        name = self.fresh('ac')
        self.helpers += [f'fn {name}(s: []u8, start: {wide}) -> {wide} {{', f'    mut sum: {wide} = start',
                         f'    for b in {r.choice(("s[0..s.len]", "s[0..s.len]", "s"))} {{ sum += b as {wide} }}',
                         '    return sum', '}']
        array = self.fresh('aa')
        self.lets.append(f'    let {array} = [{length}]u8 {{{", ".join(map(str, values))}}}')
        exact = top - sum(values)
        for start in sorted({exact, exact + 1, top - 255 * length, top - 255 * length + 1, 0}):
            if 0 <= start <= top:
                self.calls.append((start + sum(values) > top, f'    print({name}({array}, {start}))'))

    def call_count(self):
        """Self-call sums that count calls may wrap; one literal more must stay checked."""
        r = self.rng
        ty = r.choice(('i64', 'u64'))
        name = self.fresh('cc')
        extra = r.choice((0, 1, 1, 2, LIMITS[ty][1]))
        tail = f' + {extra}' if extra else ''
        self.helpers += [f'fn {name}(n: i32) -> {ty} {{', '    if n <= 0 { return 1 }',
                         f'    return {name}(n - 1) + {name}(n - 2){tail}', '}']
        self.calls.append((extra > 2, f'    print({name}({r.randint(0, 12)}))'))

    def compared_sum(self):
        """x + k against y, alone and as the condition of a loop that steps x: the native test goes without the sum."""
        r = self.rng
        ty = r.choice(WIDE_UNSIGNED)
        top = INTEGER_TYPES[ty].high
        k = r.choice((1, 2, 7, 8, 255, top - 1, top))
        total = r.choice((f'x + {k}', f'{k} + x'))
        op = r.choice(('<', '<=', '>', '>='))
        name, loop = self.fresh('cs'), self.fresh('cl')
        test = r.choice((f'{total} {op} y', f'y {op} {total}'))
        self.helpers += [f'fn {name}(x: {ty}, y: {ty}) -> bool {{ return {test} }}']
        for x in {0, top - k, top - k + 1, r.randint(0, top)}:
            for y in {0, k - 1, k, top, min(top, x + k), max(0, min(top, x + k + self.edge()))}:
                self.calls.append((x + k > top, f'    print({name}({min(x, top)}, {y}))'))
        step, near = r.randint(1, 5), r.choice((0, top - r.randint(0, 40)))
        end = min(top, near + r.randint(0, 30))
        k = r.randint(1, 9)
        self.helpers += [f'fn {loop}(from: {ty}, end: {ty}) -> {ty} {{', '    mut x = from', '    mut rounds: ' + ty + ' = 0',
                         f'    while x + {k} {r.choice(("<", "<="))} end and rounds < 40 {{', f'        x += {step}', '        rounds += 1', '    }',
                         '    return rounds', '}']
        # Near the top of the type the sum or the step may trap; this call then ends the program.
        self.calls.append((near > 0, f'    print({loop}({near}, {end}))'))

    def short_shift(self):
        """A value with a known largest value shifted by a count from the caller, around the last bit that fits."""
        r = self.rng
        ty = r.choice(WIDE_UNSIGNED)
        bits = INTEGER_TYPES[ty].bits
        text, most = r.choice(((f'(x & 255) as u8 as {ty}', 255), ('(x & 1023)', 1023), (f'(x >> {bits - 5})', 31), ('x', (1 << bits) - 1)))
        name = self.fresh('sh')
        self.helpers += [f'fn {name}(x: {ty}, count: {ty}) -> {ty} {{ return {text} << count }}']
        for value in {0, 1, most, r.randint(0, most)}:
            x = value << (bits - 5) if '>>' in text else value
            for count in {0, bits - most.bit_length(), max(0, bits - value.bit_length() + self.edge()), bits - 1, bits, r.randint(0, bits)}:
                self.calls.append((count >= bits or value << count >= 1 << bits, f'    print({name}({x}, {count}))'))

    def program(self):
        r = self.rng
        for _ in range(r.randint(3, 6)):
            rule = r.choice(self.RULES)
            if rule == 'range_add': self.range_op('+')
            elif rule == 'range_sub': self.range_op('-')
            elif rule == 'range_mul': self.range_op('*')
            elif rule == 'cast_guard': self.cast_guard()
            elif rule == 'cast_widen': self.cast_widen()
            elif rule == 'index_step': self.index_step()
            elif rule == 'accumulator': self.accumulator()
            elif rule == 'compared_sum': self.compared_sum()
            elif rule == 'short_shift': self.short_shift()
            else: self.call_count()
        # A trap ends the program, so keep one predicted trap and run it last:
        # every other probe's result is then printed and compared.
        safe = [line for traps, line in self.calls if not traps]
        risky = [line for traps, line in self.calls if traps]
        risky = [r.choice(risky)] if risky else []
        return '\n'.join(self.helpers + ['fn main() {'] + self.lets + safe + risky + ['}']) + '\n'


def generate_elision(seed):
    return ElisionGen(seed).program()


class LocalsGen:
    """Few variables that branches, loops, early exits and inlined helpers read and write again and
    again, with checked sums, copies between variables, views and loops that copy elements."""

    HELPERS = """fn step(a: usize, b: usize) -> usize {
    let sum = a + b
    if sum > 5000 { return sum % 4999 }
    return sum
}
fn low(a: usize) -> u32 { return (a & 1023) as u32 * 3 }
fn word(data: []u8, at: usize) -> usize {
    if at + 2 > data.len { return data.len }
    return data[at] as usize * 256 + data[at + 1] as usize
}
fn put(out: mut []u8, at: usize, value: usize) -> usize {
    let place = at % out.len
    out[place] = (value & 255) as u8
    return place + 1
}
type State { count: usize, sum: u32 }
type Part { view: []u8, at: usize }
fn last(p: ref Part) -> usize {
    if p.at >= p.view.len { return p.view.len }
    return p.view[p.at] as usize + p.view[p.view.len - 1] as usize
}
fn grow(s: mut State, by: usize) {
    s.count += by
    s.sum = (s.sum + by as u32) & 65535
}"""

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.loops = 0

    def name(self):
        return self.rng.choice(('a', 'b', 'c', 'd'))

    def value(self, depth=0):
        """A usize; the sums of a few of them stay far from the limit."""
        r = self.rng
        roll = r.randrange(11 if depth < 2 else 5)
        if roll < 4: return self.name()
        if roll == 4: return str(r.choice((0, 1, 2, 3, 7, 16, 63, 200)))
        left, right = self.typed(depth + 1), self.value(depth + 1)
        if roll == 5: return f'({left} + {right})'
        if roll == 6: return f'(({left}) % {r.choice((3, 17, 64, 1000))})'
        if roll == 7: return f'step({left}, {right})'
        if roll == 8: return f'word(data, ({left}) % 50)'
        if roll == 9: return f'(({left}) * {r.choice((1, 2, 5))})'
        return r.choice(('s.count', 'data.len', '(u as usize)', '(data[(%s) %% data.len] as usize)' % left))

    def typed(self, depth):
        """A value that says its own type: a number alone is an i32 unless the other side says more."""
        value = self.value(depth)
        return self.name() if value.isdecimal() else value

    def test(self):
        r = self.rng
        one = f'{self.typed(1)} {r.choice(("<", "<=", ">", "==", "!="))} {self.value(1)}'
        if r.random() < 0.3: one += f' {r.choice(("and", "or"))} {self.name()} < {self.value(1)}'
        return one

    def copies(self, pad):
        r = self.rng
        i = f'at{self.loops}'
        self.loops += 1
        offsets = [r.choice(('', '', ' + 1', ' + 3', ' + k')) for _ in range(2)]
        to, source = r.choice((('out', 'data'), ('out', 'part'), ('out', 'out'), ('wide', 'wide'), ('wide', 'more')))
        length = 64 if to == 'out' else 40
        lets = [f'{pad}let k = {self.typed(1)} % 20', f'{pad}let start = {self.typed(1)} % 12',
                f'{pad}let end = {self.typed(1)} % {length - 18}']
        if source == 'part':
            lets += [f'{pad}let from = data[{self.name()} % data.len..data.len]']
            source = 'from'
        # Most copies stay inside; a few run past the end and trap in their round.
        if source == 'from' or source == 'data' and r.random() < 0.9:
            lets += [f'{pad}if end + 20 <= {source}.len {{']
            return lets + [f'{pad}    for {i} in start..end {{ {to}[{i}{offsets[0]}] = {source}[{i}{offsets[1]}] }}', f'{pad}}}']
        return lets + [f'{pad}for {i} in start..end {{ {to}[{i}{offsets[0]}] = {source}[{i}{offsets[1]}] }}']

    def statement(self, depth, looped, pad):
        r = self.rng
        roll = r.randrange(100)
        x = self.name()
        if roll < 14: return [f'{pad}{x} = {self.name()}']
        if roll < 28: return [f'{pad}{x} += {self.value(1)}', f'{pad}{x} = {x} % 100000']
        if roll < 38: return [f'{pad}{x} = {self.value()} % 100000']
        if roll < 43:
            y = self.name()
            return [f'{pad}if true {{', f'{pad}    let held = {x}', f'{pad}    {x} = {y}', f'{pad}    {y} = held', f'{pad}}}']
        if roll < 48: return [f'{pad}u = (u + low({self.value(1)})) & 1048575']
        if roll < 53: return [f'{pad}{x} = put(mut out, {self.value(1)}, {self.value(1)})']
        if roll < 57: return [f'{pad}grow(mut s, {self.typed(1)} % 9)', f'{pad}s.count = s.count % 1000']
        if roll < 62:
            return [f'{pad}if true {{', f'{pad}    let from = {self.typed(1)} % data.len',
                    f'{pad}    let part = data[from..data.len]', f'{pad}    let t = Part {{ view: part, at: {self.typed(1)} % 60 }}',
                    f'{pad}    if part.len > {r.randrange(9)} {{ {x} = last(t) + t.view.len + part[part.len - 1] as usize }}', f'{pad}}}']
        if roll < 66: return [f'{pad}print({x}, u, s.count)']
        if roll < 69 and looped: return [f'{pad}if {self.test()} {{ {r.choice(("break", "continue"))} }}']
        if roll < 71: return [f'{pad}if {self.test()} {{ return {self.name()} }}']
        if roll < 77: return [f'{pad}if true {{', *self.copies(pad + '    '), f'{pad}}}']
        if depth > 2: return [f'{pad}{x} = {self.value()} % 100000']
        if roll < 90:
            lines = [f'{pad}if {self.test()} {{', *self.block(depth + 1, looped, pad + '    ')]
            if r.random() < 0.6: lines += [f'{pad}}} else {{', *self.block(depth + 1, looped, pad + '    ')]
            return [*lines, f'{pad}}}']
        self.loops += 1
        return [f'{pad}for n{self.loops} in 0..{r.randrange(1, 7)} {{', f'{pad}    {self.name()} = n{self.loops}',
                *self.block(depth + 1, True, pad + '    '), f'{pad}}}']

    def block(self, depth, looped, pad):
        return [line for _ in range(self.rng.randint(2, 6)) for line in self.statement(depth, looped, pad)]

    def program(self):
        lines, r = [self.HELPERS], self.rng
        for at in range(3):
            lines += [f'fn work{at}(data: []u8, out: mut []u8, start: usize) -> usize {{', '    mut a = start',
                      '    mut b: usize = 1', '    mut c = data.len', '    mut d: usize = 0', '    mut u: u32 = 5',
                      '    mut s = State { count: start, sum: 0 }', '    mut wide = [40]u32 { repeat 0 }',
                      '    mut more = [40]u32 { repeat 0 }',
                      '    for at in 0..40 { more[at] = at as u32 * 1000003 }',
                      *self.block(0, False, '    '), *self.block(0, False, '    '),
                      '    mut sum: u32 = 0', '    for item in wide { sum = (sum * 31 + item) & 65535 }',
                      '    print(a, b, c, d, u, s.count, s.sum, sum)', '    return a', '}']
        lines += ['fn main() {', '    mut data = [80]u8 { repeat 0 }', '    for at in 0..80 { data[at] = (at * 37 % 251) as u8 }',
                  '    mut out = [64]u8 { repeat 9 }', '    mut mixed: u32 = 0']
        for at in range(3):
            for start in (0, r.randrange(300)):
                lines += [f'    print(work{at}(data[0..{r.choice((80, 41, 17))}], mut out, {start}))',
                          '    mixed = 1',
                          '    for item in out { mixed = (mixed * 31 + item as u32) & 1048575 }', '    print(mixed)']
        return '\n'.join([*lines, '}']) + '\n'


def generate_locals(seed):
    return LocalsGen(seed).program()


def generate_simd(seed):
    """Eight consecutive seeds span every signed and unsigned 128-bit integer shape."""
    rng = random.Random(seed)
    bits = 8 << ((seed // 2) % 4)
    signed = seed % 2 == 0
    kind = ('i' if signed else 'u') + str(bits)
    count = 128 // bits
    low = -(1 << (bits - 1)) if signed else 0
    high = low + (1 << bits) - 1

    def value():
        return rng.choice((low, low + 1, high, high - 1, 0, 1, rng.randint(low, high)))

    def array():
        return f'[{count}]{kind} {{ ' + ', '.join(str(value()) for _ in range(count)) + ' }'

    lines = ['import "base:simd"', '', 'fn main() {',
             f'    mut x = simd.from_array({array()})',
             f'    let y = simd.from_array({array()})',
             '    x = simd.wrapping_add(x, y)']
    for _ in range(8):
        lane = rng.randrange(count)
        rhs = rng.choice(('x', 'y', f'simd.splat({kind}, {count}, {value()})'))
        operation = rng.choice((f'simd.wrapping_add(x, {rhs})',
                                f'simd.replace(x, {lane}, {value()})',
                                f'simd.replace(x, {lane}, simd.extract({rhs}, {rng.randrange(count)}))'))
        lines += [f'    x = {operation}', f'    print(simd.extract(x, {lane}), x == y)']
    lines += ['    for item in simd.to_array(x) { print(item) }', '}']
    return '\n'.join(lines) + '\n'


GENERATORS = {'mixed': generate, 'elision': generate_elision, 'locals': generate_locals, 'simd': generate_simd}


# Runs __run in each artifact directory with the production host adapter.
NODE_RUNNER = r'''
import {readFile} from 'node:fs/promises';
import path from 'node:path';
const {instantiate} = await import(process.argv[2]);
const input = [];
for await (const chunk of process.stdin) input.push(chunk);
const bytes = Buffer.concat(input);
const results = [];
for (const directory of process.argv.slice(3)) {
  const manifest = JSON.parse(await readFile(path.join(directory, 'module.json'), 'utf8'));
  const output = [];
  let offset = 0;
  const instance = await instantiate(await readFile(path.join(directory, 'module.wasm')),
    text => output.push(Buffer.from(text)),
    {read: view => {
       const count = bytes.copy(view, 0, offset, offset + view.length);
       offset += count;
       return count;
     }, write: bytes => { output.push(Buffer.from(bytes)); return 0; }, error: () => 0});
  let status, report, frames;
  try { status = 'exit:' + Number(instance.exports[manifest.__run.symbol]()); }
  catch (error) {
    if (!(error instanceof WebAssembly.RuntimeError)) throw error;
    status = 'trap';
    report = error.trapReport || error.message;
    frames = error.stack?.match(/wasm-function\[\d+\]:0x[0-9a-f]+/gi);
  }
  results.push({status, report, frames, output: Buffer.concat(output).toString('base64')});
}
console.log(JSON.stringify(results));
'''


class Inconclusive(Exception):
    """The program exceeded an interpreter budget; it says nothing about parity."""


class StepLimit(Inconclusive):
    def __init__(self, diagnostic):
        super().__init__(diagnostic.message)
        token = diagnostic.token
        self.site = {'file': token.file, 'line': token.line, 'column': token.col}


def interpret(typed, stdin=b'', *, steps=DEFAULT_STEPS, capture_sites=False):
    from crank_lang.frontend.frontend import Fault, error_messages
    from crank_lang.interpreter.runtime import Interpreter, Result
    chunks = []
    vm = Interpreter(typed, lambda text: chunks.append((text + '\n').encode()),
                     limit=steps, input_reader=io.BytesIO(stdin).read, byte_writer=chunks.append)
    try:
        value = vm.run()
        if isinstance(value, Result):
            if value.error is None:
                value = value.value
            else:
                messages = error_messages(typed.records, typed.functions['main'].attrs['return'])
                vm.output(value.error if messages is None else messages[value.error.tag - 1])
                value = 1
        status = f'exit:{value if isinstance(value, int) else 0}'
    except Fault as error:
        if error.diagnostic.code == 'R001':
            raise StepLimit(error.diagnostic) from error
        status = 'trap'
        if capture_sites and error.diagnostic.token is not None:
            token = error.diagnostic.token
            result = {'status': status, 'output': b''.join(chunks)}
            record_trap_site(result, f'{token.file}:{token.line}:{token.col}: error[{error.diagnostic.code}]: ')
            return result
    except RecursionError as error:
        raise Inconclusive('host recursion limit') from error
    return {'status': status, 'output': b''.join(chunks)}


def execute(source, workdir, release=False, *, steps=DEFAULT_STEPS):
    """Return {backend: {'status', 'output'}} for the four executions of source."""
    from tools.checks.conformance import checked
    workdir = Path(workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    path = workdir / 'main.crk'
    path.write_text(source, encoding='utf-8')
    return execute_checked(checked(path), workdir, release, steps=steps)


def native_status(code, stderr, release):
    """Recognize Clang's trap instruction without treating crashes as checked traps."""
    from crank_lang.tooling.run_tests import TRAP_REPORT, native_trap_status
    if native_trap_status(code):
        # Only debug executables include the runtime's final trap report.
        last = stderr.rstrip(b'\r\n').rpartition(b'\n')[2].decode('utf-8', errors='replace')
        if release or TRAP_REPORT.fullmatch(last):
            return 'trap'
    return f'exit:{code}'


def record_trap_site(result, report, frames=None):
    # Compare the source check, excluding dynamic diagnostic text. Plain
    # Wasm can instead identify the instruction and its callers in this build.
    match = re.fullmatch(r'(.+:[1-9][0-9]*:[1-9][0-9]*: error\[R[0-9]+\]): .*', report)
    if match:
        result['trap_site'] = match[1]
    elif frames and report:
        result['trap_site'] = ' '.join(frames) + ': ' + report


def execute_checked(typed, workdir, release, stdin=b'', *, reuse_build=False, steps=DEFAULT_STEPS,
                    capture_sites=False):
    from crank_lang.backends.c.backend import build
    from crank_lang.backends.c.native_build import host_target
    from tools.checks.conformance import command
    from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
    results = {'interpreter': interpret(typed, stdin, steps=steps, capture_sites=capture_sites)}
    clang = workdir / ('release' if release else 'debug')
    if not reuse_build:
        build(typed, clang, optimize=release)
        build_direct(typed, workdir / 'direct')
    native = command([clang / host_target().program_name], input=stdin, timeout=30, cwd=workdir)
    results['native'] = {'status': native_status(native.returncode, native.stderr, release),
                         'output': native.stdout}
    if capture_sites and not release and results['native']['status'] == 'trap':
        last = native.stderr.rstrip(b'\r\n').rpartition(b'\n')[2]
        record_trap_site(results['native'], last.decode('utf-8', errors='replace'))
    runner = workdir / 'runner.mjs'
    runner.write_text(NODE_RUNNER, encoding='utf-8')
    wasm = command(['node', runner, (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), clang, workdir / 'direct'],
                   input=stdin, timeout=60, cwd=workdir)
    wasm.check_returncode()
    clang_wasm, direct = json.loads(wasm.stdout)
    for name, result in (('clang-wasm', clang_wasm), ('direct-wasm', direct)):
        results[name] = {'status': result['status'], 'output': base64.b64decode(result['output'])}
        if capture_sites and result['status'] == 'trap':
            record_trap_site(results[name], result.get('report', ''), result.get('frames'))
    return results


def divergence(results):
    """None when every backend agrees, else the names of the disagreeing groups."""
    groups = {}
    for name, result in results.items():
        groups.setdefault((result['status'], result['output']), []).append(name)
    return None if len(groups) == 1 else sorted(groups.values())


def check_seed(seed, release=False, keep=None, profile='mixed', steps=DEFAULT_STEPS):
    """Run one seed; return a JSON-ready report entry."""
    with tempfile.TemporaryDirectory(prefix=f'fuzz-{seed}-') as temp:
        try:
            source = GENERATORS[profile](seed)
            results = execute(source, Path(keep or temp) / str(seed), release, steps=steps)
        except Inconclusive as error:
            return {'seed': seed, 'outcome': 'inconclusive', 'detail': str(error)}
        except Exception as error:  # a generator or build failure is a finding too
            detail = getattr(getattr(error, 'diagnostic', None), 'code', '') or type(error).__name__
            message = getattr(getattr(error, 'diagnostic', None), 'message', None) or str(error)
            if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                stderr = error.stderr.decode(errors='replace') if isinstance(error.stderr, bytes) else error.stderr
                message += '\n' + stderr
            return {'seed': seed, 'outcome': 'error', 'detail': f'{detail}: {message}'[:2000]}
    groups = divergence(results)
    entry = {'seed': seed, 'outcome': 'diverged' if groups else 'agreed',
             'status': results['interpreter']['status']}
    if groups:
        entry['groups'] = groups
        entry['results'] = {name: {'status': r['status'], 'output': r['output'].decode(errors='replace')}
                            for name, r in results.items()}
    return entry


def validate_budgets(steps, trials, reduce_failure):
    if steps is not None and (type(steps) is not int or steps < 1):
        raise ValueError('--steps must be positive')
    if trials is not None:
        if not reduce_failure:
            raise ValueError('--trials requires --minimize')
        if type(trials) is not int or not 1 <= trials <= MAX_TRIALS:
            raise ValueError(f'--trials must be between 1 and {MAX_TRIALS}')


def run_cli(seed, count, profile, release, as_json, reduce_failure=False, *, steps=None, trials=None):
    """Run a bounded serial campaign from the public command line."""
    validate_budgets(steps, trials, reduce_failure)
    if steps is None:
        steps = DEFAULT_STEPS
    if reduce_failure and trials is None:
        trials = MAX_TRIALS
    if reduce_failure and count != 1:
        raise ValueError('--minimize requires --count 1')
    if not 1 <= count <= 100:
        raise ValueError('--count must be between 1 and 100')
    if not 0 <= seed <= (1 << 64) - count:
        raise ValueError('the seed range must fit unsigned 64-bit integers')
    if not (shutil.which('node') and shutil.which('clang')):
        raise ValueError('node and clang are required')
    entries = []
    for current in range(seed, seed + count):
        # A compiler or host diagnostic must not corrupt the JSON report.
        with redirect_stdout(sys.stderr):
            entry = check_seed(current, release, profile=profile, steps=steps)
            if reduce_failure and entry['outcome'] == 'diverged':
                try:
                    source = GENERATORS[profile](current)
                    statuses = {name: result['status'] for name, result in entry['results'].items()}
                    entry['reproducer'] = minimize(source, release, trials=trials,
                                                   expected=entry['groups'], expected_statuses=statuses,
                                                   steps=steps)
                except Exception as error:
                    # A reduction failure must never hide the original finding.
                    entry['reduction_error'] = str(error)[:2000] or type(error).__name__
        if entry['outcome'] != 'agreed':
            entry['replay'] = f'crank fuzz --seed {current} --profile {profile}' + (' --release' if release else '')
            if steps != DEFAULT_STEPS:
                entry['replay'] += f' --steps {steps}'
            if reduce_failure:
                entry['replay'] += f' --minimize --trials {trials}'
        entries.append(entry)
        if not as_json:
            detail = entry.get('detail') or entry.get('groups') or entry.get('status')
            print(f"seed {current}: {entry['outcome']} ({detail})", flush=True)
            if 'reproducer' in entry:
                print(entry['reproducer'], flush=True)
            if 'reduction_error' in entry:
                print(f"Reduction failed: {entry['reduction_error']}", flush=True)
            if 'replay' in entry:
                print(f"Replay: {entry['replay']}", flush=True)
    agreed = sum(entry['outcome'] == 'agreed' for entry in entries)
    ok = agreed == count
    if as_json:
        print(json.dumps({'ok': ok, 'seed': seed, 'count': count, 'profile': profile,
                          'release': release, 'steps': steps,
                          'trial_limit': trials, 'entries': entries}, indent=2))
    else:
        print(f'{agreed}/{count} seeds agreed')
    return 0 if ok else 1


def signature(results):
    groups = divergence(results)
    if groups is None:
        return None
    # The same backend can disagree on output in one run and trap in another.
    return groups, {name: result['status'] for name, result in results.items()}


def minimize(source, release=False, *, trials=None, expected=None, expected_statuses=None,
             steps=DEFAULT_STEPS):
    """Greedy line/block deletion that keeps the program valid and the divergence shape."""
    from crank_lang.frontend.frontend import Fault

    def shape(text):
        with tempfile.TemporaryDirectory(prefix='fuzz-min-') as temp:
            try:
                return signature(execute(text, temp, release, steps=steps))
            except (Fault, Inconclusive, subprocess.CalledProcessError, ValueError):
                return None

    target = shape(source)
    if target is None:
        raise ValueError('source does not diverge')
    groups, statuses = target
    if ((expected is not None and groups != expected)
            or (expected_statuses is not None and statuses != expected_statuses)):
        raise ValueError('divergence changed during replay')
    lines = source.splitlines()
    changed = True
    while changed and trials != 0:
        changed = False
        index = len(lines) - 1
        while index >= 0 and trials != 0:
            end = index
            if lines[index].rstrip().endswith('{'):
                depth = 0
                for end in range(index, len(lines)):
                    depth += lines[end].count('{') - lines[end].count('}')
                    if depth <= 0:
                        break
            if trials is not None:
                trials -= 1
            candidate = lines[:index] + lines[end + 1:]
            if shape('\n'.join(candidate) + '\n') == target:
                lines = candidate
                changed = True
            index = min(index, len(lines)) - 1
    reduced = '\n'.join(lines) + '\n'
    if reduced != source and shape(reduced) != target:
        raise ValueError('divergence changed after reduction')
    return reduced


MAX_INPUT = 65536


def mutate_inputs(original, count, seed):
    """Yield the baseline, then bounded edits of the same original, never a growing chain."""
    rng = random.Random(seed)
    yield original
    for index in range(count):
        data = bytearray(original)
        if not data:
            data.extend(rng.randbytes(1 + index % 16))
        else:
            offset = rng.randrange(len(data))
            width = rng.randint(1, min(16, len(data) - offset))
            operation = index % 4
            if operation == 1:
                del data[offset:offset + width]
            elif operation == 2 and len(data) < MAX_INPUT:
                at = rng.randrange(len(data) + 1)
                data[at:at] = rng.randbytes(min(width, MAX_INPUT - len(data)))
            elif operation == 3:
                byte = rng.choice((0, 10, 127, 128, 255))
                data[offset:offset + width] = bytes([byte]) * width
            if data == original:
                data[offset] ^= 1 << rng.randrange(8)
        yield bytes(data)


def automatic_input_reduction(results):
    # Never turn an unlocated crash or process signal into a deletion oracle.
    for result in results.values():
        status = result['status']
        if status == 'trap':
            if not result.get('trap_site'):
                return False
        elif not re.fullmatch(r'exit:[0-9]{1,3}', status) or int(status[5:]) > 255:
            return False
    return True


def input_details(results):
    # Different statuses already split the divergence groups. Preserve
    # independent stdout disagreements even across those groups.
    outputs = {}
    sites = {}
    for name, result in results.items():
        outputs.setdefault(result['output'], []).append(name)
        if 'trap_site' in result:
            sites[name] = result['trap_site']
    return sorted(outputs.values()), sites


def reproduced_input(results, expected):
    if expected is None or signature(results) != signature(expected):
        return False
    outputs, sites = input_details(results)
    expected_outputs, expected_sites = input_details(expected)
    # Older reports do not record trap sites.
    return outputs == expected_outputs and all(sites.get(name) == site for name, site in expected_sites.items())


def minimize_input(data, expected, run, *, trials=MAX_TRIALS, details=None):
    """Delete byte ranges while preserving each backend's status and agreement group."""
    def matches(candidate):
        current = run(candidate)
        return (expected is not None and signature(current) == expected
                and (details is None or input_details(current) == details))

    return reduce_bytes(data, matches, trials, 'divergence', try_middle=True)


def minimize_step_limit(typed, data, steps, site, trials):
    """Retry only the interpreter. No compiled backend ran for the failed input."""
    def matches(candidate):
        try:
            interpret(typed, candidate, steps=steps)
        except StepLimit as limit:
            return limit.site == site
        return False

    return reduce_bytes(data, matches, trials, 'step limit')


def deletion_ranges(size, width, try_middle):
    for start in range(0, size, width):
        yield start, start + width
    # If neither half can go, a short header and terminator may both
    # matter. Try up to four larger cuts before searching smaller chunks.
    if try_middle and width == size // 2:
        for edge in (1, 2, 4, 8):
            if size - 2 * edge <= width:
                break
            yield edge, size - edge


def reduce_bytes(data, matches, trials, finding, *, try_middle=False):
    if not matches(data):
        raise ValueError(f'{finding} changed during replay')
    original = data
    width = len(data)
    attempts = 0
    while width and attempts < trials:
        for start, end in deletion_ranges(len(data), width, try_middle and data is original):
            if attempts >= trials:
                break
            candidate = data[:start] + data[end:]
            attempts += 1
            if matches(candidate):
                data = candidate
                # Restart at the new midpoint after a successful deletion.
                width = (len(data) + 1) // 2
                break
        else:
            width //= 2
    if data != original and not matches(data):
        raise ValueError(f'{finding} changed after reduction')
    return data, attempts


def replay_error(path, error):
    diagnostic = getattr(error, 'diagnostic', None)
    detail = f'{diagnostic.code}: {diagnostic.message}' if diagnostic else str(error)
    return {'program': str(path), 'detail': detail,
            'outcome': 'inconclusive' if isinstance(error, Inconclusive) else 'error'}


def saved_case(path, reduced):
    """Read only the input, build mode and expected results. Never select code from the report."""
    if not path.is_file():
        raise ValueError('--case requires a regular JSON file')
    limit = 2 * 1024 * 1024
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('--case exceeds 2 MiB')
    report = json.loads(raw)
    if not isinstance(report, dict) or type(report.get('release')) is not bool:
        raise ValueError('--case requires a saved finding with a release setting')

    def decode(data, key):
        value = data.get(key)
        if not isinstance(value, str):
            raise ValueError(f'--case requires {key}')
        return base64.b64decode(value, validate=True)

    prefix = 'minimized_' if reduced else ''
    stdin = decode(report, prefix + 'input_base64')
    size = report.get(prefix + 'input_bytes')
    if type(size) is not int or len(stdin) != size or size > MAX_INPUT:
        raise ValueError('invalid saved input size')
    steps = report.get('steps', DEFAULT_STEPS)
    if type(steps) is not int or steps < 1:
        raise ValueError('invalid saved interpreter step limit')
    if report.get('outcome') == 'inconclusive':
        site = report.get('step_limit_site')
        if ('steps' not in report or 'results' in report or 'groups' in report
                or not isinstance(site, dict) or set(site) != {'file', 'line', 'column'}
                or not isinstance(site['file'], str)
                or any(type(site[k]) is not int or site[k] < 1 for k in ('line', 'column'))):
            raise ValueError('invalid saved interpreter step limit site')
        return stdin, report['release'], steps, None, site
    if report.get('outcome') != 'diverged' or 'step_limit_site' in report:
        raise ValueError('--case requires a saved divergence or interpreter step limit')
    entries = report.get('results')
    backends = ('interpreter', 'native', 'clang-wasm', 'direct-wasm')
    if not isinstance(entries, dict) or set(entries) != set(backends):
        raise ValueError('--case requires results from all four backends')
    expected = {}
    for name in backends:
        entry = entries[name]
        status = entry.get('status') if isinstance(entry, dict) else None
        if not isinstance(status, str) or not re.fullmatch(r'trap|exit:-?[0-9]+', status):
            raise ValueError(f'invalid saved status for {name}')
        expected[name] = {'status': status, 'output': decode(entry, 'stdout_base64')}
        if 'trap_site' in entry:
            if status != 'trap' or not isinstance(entry['trap_site'], str) or not entry['trap_site']:
                raise ValueError(f'invalid saved trap site for {name}')
            expected[name]['trap_site'] = entry['trap_site']
    groups = divergence(expected)
    if not groups or groups != report.get('groups'):
        raise ValueError('saved divergence groups do not match backend results')
    return stdin, report['release'], steps, expected, None


def replay(path, input_path, release, *, mutations=0, mutation_seed=0, reduce_failure=None,
           case_path=None, reduced=False, steps=None, trials=None):
    """Compile in place to honor project permissions and imports. Run trusted code only."""
    from crank_lang.semantics.host_uses import HostUses
    from tools.checks.conformance import checked

    if reduced and case_path is None:
        raise ValueError('--reduced requires --case')
    if case_path is not None and (input_path is not None or mutations):
        raise ValueError('--case selects one saved input and cannot be combined with --input or --mutations')
    if not 0 <= mutations <= 100:
        raise ValueError('--mutations must be between 0 and 100')
    if not 0 <= mutation_seed < 1 << 64:
        raise ValueError('--mutation-seed must fit an unsigned 64-bit integer')
    validate_budgets(steps, trials, reduce_failure)
    path = path.absolute()
    if path.suffix != '.crk' or not path.is_file():
        raise ValueError('--replay requires a .crk file')
    typed = checked(path)
    if 'main' not in typed.functions:
        raise ValueError('replay requires a main function')
    graph = HostUses(typed)
    uses = {use for name in graph.reachable(['main']) for use in graph.direct(name)[0]}
    refused = sorted(uses - {'input', 'output'})
    if refused:
        raise ValueError('replay supports standard streams only, found: ' + ', '.join(refused))
    stdin = b''
    if case_path is not None:
        stdin, saved_release, saved_steps, expected, expected_site = saved_case(case_path, reduced)
        if release and not saved_release:
            raise ValueError('--release conflicts with the saved debug build')
        if steps is not None and steps != saved_steps:
            raise ValueError('--steps conflicts with the saved interpreter step limit')
        release, steps = saved_release, saved_steps
    elif input_path is not None:
        if not input_path.is_file():
            raise ValueError('--input requires a regular file')
        with input_path.open('rb') as stream:
            stdin = stream.read(MAX_INPUT + 1)
        if len(stdin) > MAX_INPUT:
            raise ValueError('--input exceeds 65536 bytes')
    if steps is None:
        steps = DEFAULT_STEPS
    report = {'program': str(path), 'release': release, 'steps': steps, 'outcome': 'agreed'}
    if reduce_failure:
        report['trial_limit'] = trials or MAX_TRIALS
    if mutations:
        report.update(mutation_seed=mutation_seed, mutations=mutations, agreed=0)
    with tempfile.TemporaryDirectory(prefix='fuzz-replay-') as temp:
        workdir = Path(temp)

        def rerun(candidate):
            return execute_checked(typed, workdir, release, candidate, reuse_build=True, steps=steps, capture_sites=True)

        for index, data in enumerate(mutate_inputs(stdin, mutations, mutation_seed)):
            try:
                # The build belongs exclusively to this checked program and temporary directory.
                results = execute_checked(typed, workdir, release, data, reuse_build=index > 0,
                                          steps=steps, capture_sites=True)
                if mutations and divergence(results) is None:
                    report['agreed'] += 1
                    continue
                reduce_with = rerun if reduce_failure else None
                if mutations and data and reduce_failure is None and automatic_input_reduction(results):
                    reduce_with = rerun
                    report['trial_limit'] = MAX_TRIALS
                report.update(replay_report(path, release, data, results, reduce_with,
                                            steps=steps, trials=trials or MAX_TRIALS))
                if case_path is not None:
                    report['reproduced'] = reproduced_input(results, expected)
                    if expected is not None and not reduced:
                        report['exact_match'] = report['reproduced'] and all(
                            results[name]['output'] == result['output'] for name, result in expected.items())
            except Exception as error:
                # Save the input even if execution stopped before all backends returned.
                report.update(replay_error(path, error), input_bytes=len(data),
                              input_base64=base64.b64encode(data).decode('ascii'))
                if case_path is not None:
                    report['reproduced'] = isinstance(error, StepLimit) and error.site == expected_site
                if isinstance(error, StepLimit):
                    report['step_limit_site'] = error.site
                    if reduce_failure:
                        save_reduction(report, lambda: minimize_step_limit(
                            typed, data, steps, report['step_limit_site'], trials or MAX_TRIALS))
            if mutations:
                report['case'] = index
            break
    return report


def replay_report(path, release, stdin, results, reduce_with=None, *, steps=DEFAULT_STEPS,
                  trials=MAX_TRIALS):
    groups = divergence(results)
    entry = {'program': str(path), 'release': release, 'steps': steps, 'input_bytes': len(stdin),
             'outcome': 'diverged' if groups else 'agreed', 'groups': groups,
             'results': {name: {'status': result['status'],
                                'stdout_base64': base64.b64encode(result['output']).decode('ascii')}
                         for name, result in results.items()}}
    if groups:
        for name, result in results.items():
            if 'trap_site' in result:
                entry['results'][name]['trap_site'] = result['trap_site']
        entry['input_base64'] = base64.b64encode(stdin).decode('ascii')
    if groups and reduce_with:
        save_reduction(entry, lambda: minimize_input(stdin, signature(results), reduce_with,
                                                     trials=trials, details=input_details(results)))
    return entry


def save_reduction(entry, reduce):
    try:
        reduced, attempts = reduce()
        entry.update(minimized_input_base64=base64.b64encode(reduced).decode('ascii'),
                     minimized_input_bytes=len(reduced), reduction_trials=attempts)
    except Exception as error:
        # Even a failed or unstable reduction must keep the original finding.
        entry['reduction_error'] = str(error)[:2000] or type(error).__name__


def parse_seeds(text):
    if ':' in text:
        start, stop = text.split(':')
        return list(range(int(start), int(stop)))
    return [int(part) for part in text.split(',')]


def add_replay_options(parser, mode):
    mode.add_argument('--replay', type=Path, metavar='FILE', help='compare stdin on a trusted Crank program')
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument('--case', type=Path, help='restore stdin and settings from a divergence or step-limit report')
    inputs.add_argument('--input', type=Path, help='stdin bytes for --replay (up to 65536 bytes)')
    parser.add_argument('--reduced', action='store_true', help='use the minimized stdin in --case')
    parser.add_argument('--mutations', type=int,
                        help='try up to 100 stdin edits and shrink stable output, exit and located trap differences')
    reduction = parser.add_mutually_exclusive_group()
    reduction.add_argument('--minimize', action='store_true', default=None,
                           help='reduce a divergent program or stdin, including step-limited stdin')
    reduction.add_argument('--no-minimize', action='store_false', dest='minimize', default=None,
                           help='skip automatic reduction with --mutations')
    parser.add_argument('--mutation-seed', type=int, help='unsigned 64-bit seed for --mutations (default 0)')
    parser.add_argument('--steps', type=int,
                        help=f'interpreter steps per seed, input or trial (default {DEFAULT_STEPS})')
    parser.add_argument('--trials', type=int,
                        help=f'--minimize deletion attempts, excluding verification (1–{MAX_TRIALS}, default {MAX_TRIALS})')


def validate_replay_options(parser, args):
    try:
        validate_budgets(args.steps, args.trials, args.minimize)
    except ValueError as error:
        parser.error(str(error))
    if args.replay is None:
        for option in ('case', 'input', 'mutations'):
            if getattr(args, option) is not None:
                parser.error(f'--{option} requires --replay')
    if args.reduced and args.case is None:
        parser.error('--reduced requires --case')
    if args.mutation_seed is not None and not args.mutations:
        parser.error('--mutation-seed requires --mutations')
    if args.minimize is False and not args.mutations:
        parser.error('--no-minimize requires --mutations')


def replay_arguments(args, entry):
    command = [sys.executable, str(ROOT / 'crank'), 'fuzz', '--replay', str(args.replay.absolute())]
    for option in ('input', 'case'):
        path = getattr(args, option)
        if path is not None:
            command.extend((f'--{option}', str(path.absolute())))
    if args.mutations is not None:
        command.extend(('--mutations', str(args.mutations)))
    if args.mutation_seed is not None:
        command.extend(('--mutation-seed', str(args.mutation_seed)))
    steps = entry.get('steps', args.steps)
    if steps is not None:
        command.extend(('--steps', str(steps)))
    if entry.get('release', args.release):
        command.append('--release')
    if args.reduced:
        command.append('--reduced')
    if args.minimize:
        command.extend(('--minimize', '--trials', str(args.trials or MAX_TRIALS)))
    elif args.minimize is False:
        command.append('--no-minimize')
    return command


def run_replay_cli(parser, args):
    if not (shutil.which('node') and shutil.which('clang')):
        parser.error('node and clang are required')
    try:
        with redirect_stdout(sys.stderr):
            entry = replay(args.replay, args.input, args.release, mutations=args.mutations or 0,
                           mutation_seed=args.mutation_seed or 0, reduce_failure=args.minimize,
                           case_path=args.case, reduced=args.reduced, steps=args.steps, trials=args.trials)
    except Exception as error:
        entry = replay_error(args.replay.absolute(), error)
    if entry['outcome'] != 'agreed':
        entry['replay'] = shlex.join(replay_arguments(args, entry))
    print(json.dumps(entry, indent=2))
    return 0 if entry['outcome'] == 'agreed' else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    add_replay_options(parser, mode)
    mode.add_argument('--seeds', default='0:50', help='START:STOP range or comma list')
    mode.add_argument('--seed', type=int, help='print and run one seed')
    parser.add_argument('--release', action='store_true', help='optimized Clang builds')
    parser.add_argument('--jobs', type=int, default=1)
    parser.add_argument('--report', type=Path, help='write a JSON report')
    parser.add_argument('--profile', choices=sorted(GENERATORS), default='mixed',
                        help='mixed programs, check-elision boundaries, reused locals, or integer SIMD operations')
    args = parser.parse_args(argv)
    validate_replay_options(parser, args)
    if args.replay is not None:
        if args.report or args.jobs != 1 or args.profile != 'mixed':
            parser.error('--replay cannot use --report, multiple jobs or generator profiles')
        return run_replay_cli(parser, args)
    if args.minimize and args.seed is None:
        parser.error('--minimize requires --seed or --replay')
    if not (shutil.which('node') and shutil.which('clang')):
        parser.error('node and clang are required')
    steps = args.steps or DEFAULT_STEPS
    if args.seed is not None:
        source = GENERATORS[args.profile](args.seed)
        if args.minimize:
            try:
                source = minimize(source, args.release, steps=steps, trials=args.trials or MAX_TRIALS)
            except ValueError as error:
                parser.error(str(error))
        print(source)
        entry = check_seed(args.seed, args.release, profile=args.profile, steps=steps) if not args.minimize else None
        if entry:
            print(json.dumps(entry, indent=2))
        return 0
    seeds = parse_seeds(args.seeds)
    started = time.monotonic()
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        entries = list(pool.map(check_seed, seeds, [args.release] * len(seeds), [None] * len(seeds),
                                [args.profile] * len(seeds), [steps] * len(seeds)))
    counts = {}
    for entry in entries:
        key = entry['outcome'] if entry['outcome'] != 'agreed' else f"agreed:{entry['status']}"
        counts[key] = counts.get(key, 0) + 1
        if entry['outcome'] == 'diverged':
            print(f"DIVERGED seed {entry['seed']}: {entry['groups']}", flush=True)
        elif entry['outcome'] == 'error':
            print(f"ERROR seed {entry['seed']}: {entry['detail'][:300]}", flush=True)
    print(json.dumps(counts, sort_keys=True))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({'release': args.release, 'profile': args.profile,
                                           'seeds': args.seeds, 'seed_count': len(seeds), 'steps': steps,
                                           'seconds': round(time.monotonic() - started, 1),
                                           'counts': counts, 'entries': entries}, indent=2) + '\n')
    return 1 if counts.get('diverged') else 0


if __name__ == '__main__':
    sys.exit(main())
