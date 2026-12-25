#!/usr/bin/env python3
"""Random programs with numbers at the limits of every integer type, compared with a model.

    python3 tools/checks/number_programs.py --seeds 0:40
    python3 tools/checks/number_programs.py --seed 7 --show

A seed gives one program of FUNCTIONS functions. Each takes numbers of any width and sign and
has guards, constants, loops, casts, shifts, table reads and calls of int.*, so that most
checks lie one step from what the compiler can prove. Three more functions hold one check each whose
test a backend may write in another form (a compared sum, a shift, a counted range), and their calls lie
on both sides of its limit. The model computes the same tree with
the whole numbers of Python by the rules of SPEC.md ("Integer types", "Integer functions",
"Range loops"), and stops where a check must trap. It shares nothing with the compiler.

The first byte of the input chooses what a run does: 0 prints every call that returns, k makes the k-th
call that must trap. So one build of each backend serves all cases. The backends are the interpreter, native
with UBSan and AddressSanitizer, native release, Clang Wasm and Direct Wasm.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
FUNCTIONS, TRAPS = 14, 12  # functions of one program, and how many trapping calls it runs
WIDTH = {f'{sign}{bits}': bits for sign in 'iu' for bits in (8, 16, 32, 64)} | {'usize': 64}
TYPES = tuple(WIDTH)
RANGE = {t: (-(1 << n - 1), (1 << n - 1) - 1) if t[0] == 'i' else (0, (1 << n) - 1) for t, n in WIDTH.items()}
PRINTED = 0  # the key of the lines printed so far in the values of a call
TABLE = (3, 1, 4, 1, 5, 9, 2, 6)


class Trap(Exception):
    """A check that must fail."""


class Return(Exception):
    pass


class Break(Exception):
    pass


def fit(ty, value):
    low, high = RANGE[ty]
    if not low <= value <= high: raise Trap
    return value


def wrap(ty, value):
    value &= (1 << WIDTH[ty]) - 1
    return value - (1 << WIDTH[ty]) if ty[0] == 'i' and value >> WIDTH[ty] - 1 else value


def clamp(ty, value): return min(max(value, RANGE[ty][0]), RANGE[ty][1])


def quotient(a, b):
    if b == 0: raise Trap
    return abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)


def shift(ty, count):
    if not 0 <= count < WIDTH[ty]: raise Trap
    return count


def rotate(ty, value, left):
    bits, value = WIDTH[ty], value & (1 << WIDTH[ty]) - 1
    return wrap(ty, value << left % bits | value >> (bits - left) % bits) if left % bits else wrap(ty, value)


def bits_of(ty, value): return format(value & (1 << WIDTH[ty]) - 1, f'0{WIDTH[ty]}b')


OPERATORS = {'+': lambda t, a, b: fit(t, a + b), '-': lambda t, a, b: fit(t, a - b), '*': lambda t, a, b: fit(t, a * b),
             '/': lambda t, a, b: fit(t, quotient(a, b)), '%': lambda t, a, b: a - b * quotient(a, b),
             '&': lambda t, a, b: a & b, '|': lambda t, a, b: a | b, '^': lambda t, a, b: a ^ b,
             '<<': lambda t, a, b: fit(t, a << shift(t, b)), '>>': lambda t, a, b: a >> shift(t, b)}
BINARY = {'wrapping_add': lambda t, a, b: wrap(t, a + b), 'wrapping_sub': lambda t, a, b: wrap(t, a - b),
          'wrapping_mul': lambda t, a, b: wrap(t, a * b), 'saturating_add': lambda t, a, b: clamp(t, a + b),
          'saturating_sub': lambda t, a, b: clamp(t, a - b), 'saturating_mul': lambda t, a, b: clamp(t, a * b),
          'wrapping_shift_left': lambda t, a, b: wrap(t, a << shift(t, b)),
          'floor_div': lambda t, a, b: fit(t, a // nonzero(b)), 'floor_rem': lambda t, a, b: a - b * (a // nonzero(b)),
          'rotate_left': lambda t, a, b: rotate(t, a, shift(t, b)), 'rotate_right': lambda t, a, b: rotate(t, a, -shift(t, b))}
UNARY = {'count_ones': lambda t, a: bits_of(t, a).count('1'),
         'leading_zeros': lambda t, a: WIDTH[t] - (a & (1 << WIDTH[t]) - 1).bit_length(),
         'trailing_zeros': lambda t, a: WIDTH[t] - len(bits_of(t, a).rstrip('0')) if a else WIDTH[t],
         'byte_swap': lambda t, a: wrap(t, int.from_bytes((a & (1 << WIDTH[t]) - 1).to_bytes(WIDTH[t] // 8, 'big'), 'little'))}
CHECKED = {'checked_add': lambda a, b: a + b, 'checked_sub': lambda a, b: a - b, 'checked_mul': lambda a, b: a * b}
COMPARE = {'<': lambda a, b: a < b, '<=': lambda a, b: a <= b, '>': lambda a, b: a > b, '>=': lambda a, b: a >= b,
           '==': lambda a, b: a == b, '!=': lambda a, b: a != b}


def nonzero(value):
    if value == 0: raise Trap
    return value


def recovered(ty, value, other):
    """A checked operation with a fallback, which is evaluated only on failure."""
    return value if RANGE[ty][0] <= value <= RANGE[ty][1] else other


def written(value): return f'({value})' if value < 0 else str(value)


class Generator:
    """An expression is (text, evaluation over the values of the locals); a statement is (lines, execution)."""

    def __init__(self, seed):
        self.rng, self.count = random.Random(seed), 0

    def near(self, ty):
        """A number at or beside a limit of any type that ty can hold."""
        low, high = RANGE[ty]
        edges = [0, 1, 2, 7, low, high, high // 2, *(edge for other in TYPES for edge in RANGE[other])]
        return clamp(ty, self.rng.choice(edges) + self.rng.choice((-1, 0, 0, 1)))

    def fresh(self):
        self.count += 1
        return f'v{self.count}'

    def constant(self, ty):
        value = self.near(ty)
        return written(value), lambda env: value

    def local(self, ty, names):
        """A local of the type, a cast of another one, or None without locals."""
        same = [name for name, held in names.items() if held == ty]
        if same and self.rng.random() < .8:
            name = self.rng.choice(same)
            return name, lambda env: env[name]
        name = self.rng.choice(list(names))
        if names[name] == ty: return name, lambda env: env[name]
        if self.rng.random() < .3:
            if WIDTH[ty] <= WIDTH[names[name]]: return f'int.truncate({ty}, {name})', lambda env: wrap(ty, env[name])
        if self.rng.random() < .3:
            other = self.near(ty)
            return f'(int.convert({ty}, {name}) catch {written(other)})', lambda env: recovered(ty, env[name], other)
        return f'({name} as {ty})', lambda env: fit(ty, env[name])

    def small(self, ty, names, limit):
        """A value from 0 up to limit, or one above it, for a count or an index."""
        text, value = self.local(ty, names)
        roll = self.rng.random()
        if roll < .1: return text, value
        size = limit + (roll < .2)
        if roll < .6: return f'(int.floor_rem({text}, {size}))', lambda env: value(env) % size
        mask = (1 << (size - 1).bit_length()) - 1
        return f'({text} & {mask})', lambda env: value(env) & mask

    def expression(self, ty, names, depth):
        r = self.rng
        if depth == 0: return self.local(ty, names)
        left, a = self.expression(ty, names, depth - 1)
        roll = r.random()
        if roll < .5:
            sign = r.choice(('+', '+', '-', '-', '*', '/', '%', '&', '|', '^', '<<', '>>'))
            work = OPERATORS[sign]
            if sign in {'<<', '>>'}:
                right, b = self.small(ty, names, WIDTH[ty])
            elif r.random() < .5:
                number = self.near(ty) or 1
                right, b = written(number), lambda env: number
            else: right, b = self.expression(ty, names, depth - 1)
            return f'({left} {sign} {right})', lambda env: work(ty, a(env), b(env))
        if roll < .7:
            name = r.choice(list(BINARY))
            work = BINARY[name]
            if 'shift' in name or 'rotate' in name: right, b = self.small(ty, names, WIDTH[ty])
            else:
                right, b = self.expression(ty, names, depth - 1)
            return f'int.{name}({left}, {right})', lambda env: work(ty, a(env), b(env))
        if roll < .8:
            name = r.choice([n for n in UNARY if n != 'byte_swap' or WIDTH[ty] > 8])
            work = UNARY[name]
            return f'int.{name}({left})', lambda env: work(ty, a(env))
        if roll < .86:
            name = r.choice(list(CHECKED))
            work = CHECKED[name]
            right, b = self.expression(ty, names, depth - 1)
            other, c = self.local(ty, names)

            def checked(env):
                value = work(a(env), b(env))
                return value if RANGE[ty][0] <= value <= RANGE[ty][1] else c(env)
            return f'(int.{name}({left}, {right}) catch {other})', checked
        if roll < .93: return f'(~{left})', lambda env: wrap(ty, ~a(env))
        if ty[0] == 'i' and roll < .97: return f'(-{left})', lambda env: fit(ty, -a(env))
        index_type = r.choice(TYPES)
        index, at = self.small(index_type, names, len(TABLE))

        def read(env):
            before, i = a(env), at(env)
            if not 0 <= i < len(TABLE): raise Trap
            return before ^ TABLE[i]
        return f'({left} ^ (table[{index}] as {ty}))', read

    def condition(self, names):
        r = self.rng
        name, sign = r.choice(list(names)), r.choice(list(COMPARE))
        ty, work = names[name], COMPARE[sign]
        if r.random() < .7: right, b = self.constant(ty)
        else: right, b = self.expression(ty, names, 1)
        text, value = f'{name} {sign} {right}', lambda env: work(env[name], b(env))
        if r.random() < .25:
            more, second = self.condition(names)
            if r.random() < .5: return f'({text} and {more})', lambda env: value(env) and second(env)
            return f'({text} or {more})', lambda env: value(env) or second(env)
        return text, value

    def block(self, names, mutable, result, depth, looping=False):
        """Statements over names (local -> type); those in mutable may change."""
        r, lines, steps = self.rng, [], []
        names = dict(names)
        for _ in range(r.randint(1, 3)):
            text, step = self.statement(names, mutable, result, depth, looping)
            lines += text
            steps.append(step)

        def run(env):
            for step in steps: step(env)
        return lines, run

    def statement(self, names, mutable, result, depth, looping):
        r = self.rng
        roll = r.random()
        if roll < .3:
            ty, name, change = r.choice(TYPES), self.fresh(), r.random() < .5
            if r.random() < .2: text, value = self.constant(ty)
            else: text, value = self.expression(ty, names, r.choice((1, 1, 2)))
            names[name] = ty
            if change: mutable.append(name)

            shown = r.random() < .4

            def bind(env):
                env[name] = value(env)
                if shown: env[PRINTED].append(f'{name} {env[name]}')
            return [f"{'mut' if change else 'let'} {name}: {ty} = {text}", *([f'print("{name}", {name})'] if shown else [])], bind
        if roll < .5 and any(name in names for name in mutable):
            name = r.choice([name for name in mutable if name in names])
            ty, sign = names[name], r.choice(('+', '-', '*', '^', '|', '&', '<<', '>>', ''))
            if sign in {'<<', '>>'}: text, value = self.small(ty, names, WIDTH[ty])
            else: text, value = self.expression(ty, names, 1)

            def change(env):
                before = env[name]
                env[name] = OPERATORS[sign](ty, before, value(env)) if sign else value(env)
            return [f'{name} {sign}= {text}'], change
        if roll < .62:
            text, value = self.condition(names)
            answer, given = self.expression(result, names, r.choice((0, 0, 1)))

            def leave(env):
                if value(env): raise Return(given(env))
            return [f'if {text} {{ return {answer} }}'], leave
        if depth == 0: return ['tick += 1'], lambda env: env.__setitem__('tick', env['tick'] + 1)
        if roll < .74:
            text, value = self.condition(names)
            yes, first = self.block(names, list(mutable), result, depth - 1, looping)
            no, second = self.block(names, list(mutable), result, depth - 1, looping)
            return ([f'if {text} {{', *indented(yes), '} else {', *indented(no), '}'],
                    lambda env: first(env) if value(env) else second(env))
        if roll < .9: return self.loop(names, mutable, result, depth)
        return self.counted(names, mutable, result, depth)

    def loop(self, names, mutable, result, depth):
        """for i in a..b, whose ends lie near a limit and at most ten apart."""
        r = self.rng
        ty, name, inclusive = r.choice(TYPES), self.fresh(), r.random() < .5
        low, high = RANGE[ty]
        span = r.randint(0, 9)
        start = r.choice((low, 0, high - span, clamp(ty, self.near(ty) - span)))
        start = min(max(start, low), high - span)
        if r.random() < .5: opening, first = written(start), lambda env: start
        else:
            text, value = self.local(ty, names)
            opening, first = f'(({text} & 3) | {written(start)})', lambda env: value(env) & 3 | start
            if ty[0] == 'i' and start < 0: opening, first = written(start), lambda env: start
        end = start + span
        inner = {**names, name: ty}
        body, run = self.block(inner, list(mutable), result, depth - 1, True)
        given = f'{opening} as {ty}' if opening.lstrip('(').rstrip(')').lstrip('-').isdigit() else opening

        def repeat(env):
            for i in range(first(env), end + inclusive):
                env[name] = i
                run(env)
        return [f"for {name} in {given}..{'=' if inclusive else ''}{written(end)} {{", *indented(body), '}'], repeat

    def counted(self, names, mutable, result, depth):
        """A while loop whose counter goes by a fixed step up or down to a bound; it may pass a limit."""
        r = self.rng
        ty, name = r.choice(TYPES), self.fresh()
        low, high = RANGE[ty]
        step, times, up = r.randint(1, 5), r.randint(0, 6), r.random() < .6
        edge = r.choice((high, high - 1, high - step, high // 2)) if up else r.choice((low, low + 1, low + step, 0))
        edge = clamp(ty, edge)
        start = clamp(ty, edge - step * times if up else edge + step * times)
        sign, compare = ('+', r.choice(('<', '<=', '!='))) if up else ('-', r.choice(('>', '>=', '!=')))
        body, run = self.block({**names, name: ty}, list(mutable), result, depth - 1, True)
        early = r.random() < .5

        def repeat(env):
            env[name] = start
            for _ in range(40):
                if not COMPARE[compare](env[name], edge): return
                if early: env[name] = OPERATORS[sign](ty, env[name], step)
                run(env)
                if not early: env[name] = OPERATORS[sign](ty, env[name], step)
            raise Endless
        lines = [f'{name} {sign}= {step}']
        body = lines + body if early else body + lines
        return [f'mut {name}: {ty} = {written(start)}', f'while {name} {compare} {written(edge)} {{', *indented(body), '}'], repeat

    def function(self, name):
        r = self.rng
        params = {f'p{i}': r.choice(TYPES) for i in range(r.randint(1, 3))}
        result = r.choice(TYPES)
        body, run = self.block(params, [], result, 2)
        more, rest = self.block(params, [], result, 1)
        answer, value = self.expression(result, params, 2)
        lines = [f"fn {name}({', '.join(f'{p}: {t}' for p, t in params.items())}) -> {result} {{", '    mut tick: i64 = 0',
                 *indented(body + more), f'    if tick > {len(body)} {{ print("tick", tick) }}', f'    return {answer}', '}']

        def call(values):
            printed = []
            env = {**dict(zip(params, values)), 'tick': 0, PRINTED: printed}
            try:
                run(env)
                rest(env)
                if env['tick'] > len(body): printed.append(f"tick {env['tick']}")
                return printed, value(env)
            except Return as result: return printed, result.args[0]
            except Trap: return printed, None
        return lines, tuple(params.values()), call


    def compared_sum(self, name):
        """x + k against y, with every order of the operands. The calls lie where the sum meets y and where it leaves the type."""
        r, ty, sign = self.rng, self.rng.choice(TYPES), self.rng.choice(list(COMPARE))
        low, high = RANGE[ty]
        k, work = self.near(ty) or 1, COMPARE[sign]
        total, first = r.choice((f'x + {written(k)}', f'{written(k)} + x')), r.random() < .5
        text = f'{total} {sign} y' if first else f'y {sign} {total}'
        limit = high - k if k > 0 else low - k
        calls = []
        for x in (limit, clamp(ty, limit + (1 if k > 0 else -1)), 0, self.near(ty)):
            calls += [(x, clamp(ty, y)) for y in (x + k - 1, x + k, x + k + 1, k, low, high)]

        def call(values):
            x, y = values
            try: total = fit(ty, x + k)
            except Trap: return [], None
            return [], str(work(total, y) if first else work(y, total)).lower()
        return [f'fn {name}(x: {ty}, y: {ty}) -> bool {{ while {text} {{ return true }} return false }}'], calls, call

    def short_shift(self, name):
        """A value with few bits shifted by a count from the caller, up to and past the last bit that fits."""
        r, ty = self.rng, self.rng.choice(TYPES)
        bits = WIDTH[ty]
        low, high = RANGE[ty]
        size = r.randint(1, bits - 1)
        narrow = [t for t in TYPES if t[0] == 'u' and WIDTH[t] < bits]
        if narrow and r.random() < .5:
            given = r.choice(narrow)
            size, text, value = WIDTH[given], f'(x as {ty})', lambda x: x
        elif r.random() < .5: given, text, value = ty, f'(x & {(1 << size) - 1})', lambda x: x & (1 << size) - 1
        else: given, text, value = ty, f'(x >> {bits - size})', lambda x: x >> bits - size
        most, room = (1 << size) - 1, bits - size
        values = {0, 1, most, most // 2 + 1, RANGE[given][1], self.near(given)}
        calls = [(clamp(given, x), min(max(count, 0), high)) for x in sorted(values) for count in (0, room - 1, room, room + 1, bits - 1, bits, high)]

        def call(values):
            x, count = values
            try: return [], OPERATORS['<<'](ty, value(x), count)
            except Trap: return [], None
        return [f'fn {name}(x: {given}, count: {ty}) -> {ty} {{ return {text} << count }}'], calls, call

    def counted_range(self, name):
        """data[a..a + k] with a and k of any type, whose sum ends at the length, one past it, or past the largest usize."""
        ty, size = self.rng.choice(TYPES), len(TABLE)
        high = RANGE[ty][1]
        pairs = [(a, end - a) for a in (0, 1, size - 1, size, size + 1) for end in (size - 1, size, size + 1)]
        pairs += [(high, 0), (high, 1), (1, high), (high, high), (high - 1, 2), (high - 2, size), (size, high - size + 1), (-1, 1), (0, -1)]
        calls = [(clamp(ty, a), clamp(ty, k)) for a, k in pairs]

        def call(values):
            a, k = values
            return [], k if a >= 0 and k >= 0 and a + k <= size else None
        return [f'fn {name}_part(data: []u8, from: usize, size: usize) -> usize {{ return data[from..from + size].len }}',
                f'fn {name}(a: {ty}, k: {ty}) -> usize {{ let data = table return {name}_part(data, a as usize, k as usize) }}'], calls, call


class Endless(Exception):
    """The program would run on; the seed takes another function."""


def indented(lines): return ['    ' + line for line in lines]


def generate(seed):
    """(program, output of the run with 0, outputs before the trap of the other runs)."""
    g, functions, returning, trapping = Generator(seed), [], [], []
    while len(functions) < FUNCTIONS:
        name = f'f{len(functions)}'
        lines, types, call = g.function(name)
        calls = [[g.near(ty) for ty in types] for _ in range(12)]
        try: found = [(values, *call(values)) for values in calls]
        except Endless: continue
        functions.append('\n'.join(lines))
        for values, printed, value in found:
            text = f"{name}({', '.join(map(str, values))})"
            if value is None: trapping.append((text, printed))
            else: returning.append((text, [*printed, f'{name} {value}']))
    g.rng.shuffle(trapping)
    del trapping[TRAPS:]
    for make in (g.compared_sum, g.short_shift, g.counted_range):
        name, beside = make.__name__, []
        lines, calls, call = make(name)
        functions.append('\n'.join(lines))
        for values in dict.fromkeys(calls):
            text = f"{name}({', '.join(map(str, values))})"
            printed, value = call(values)
            if value is None: beside.append((text, printed))
            else: returning.append((text, [f'{name} {value}']))
        g.rng.shuffle(beside)
        trapping += beside[:TRAPS]
    main = ['fn main(all: host.Host) {', '    let which = chosen(move all)', '    if which == 0 {',
            *(f'        print("{text.split("(")[0]}", {text})' for text, _ in returning), '    }']
    for number, (text, _) in enumerate(trapping, 1):
        main.append(f'    if which == {number} {{ print("before") print({text}) print("after") }}')
    source = '\n'.join([PRELUDE, *functions, *main, '}', ''])
    return source, ''.join(line + '\n' for _, lines in returning for line in lines), ['before\n' + ''.join(p + '\n' for p in printed) for _, printed in trapping]


# Reads which run this is, as one byte of the input.
CHOSEN = '''fn chosen(h: host.Host) -> i32 {
    mut heap = system_allocator()
    with IO = stdio(h) {
        let text = io.read_all(mut heap) catch |_e| { return 255 }
        return text[0] as i32
    }
}'''
PRELUDE = f'''import "base:mem"
import "core:host"
import "core:io"
const table: [{len(TABLE)}]u8 = [{len(TABLE)}]u8 {{ {', '.join(map(str, TABLE))} }}
{CHOSEN}'''

RUNNER = r'''
import {readFile} from 'node:fs/promises';
import path from 'node:path';
const {instantiate} = await import(process.argv[2]);
const count = Number(process.argv[3]), results = [];
for (const directory of process.argv.slice(4)) {
  const manifest = JSON.parse(await readFile(path.join(directory, 'module.json'), 'utf8'));
  const code = await readFile(path.join(directory, 'module.wasm')), runs = [];
  for (let which = 0; which < count; which++) {
    const output = [];
    let read = false, status = 'done';
    const instance = await instantiate(code, text => output.push(Buffer.from(text)),
      {read: view => { if (read || !view.length) return 0; read = true; view[0] = which; return 1; },
       write: bytes => { output.push(Buffer.from(bytes)); return 0; }, error: () => 0});
    try { instance.exports[manifest.__run.symbol](); }
    catch (error) { if (!(error instanceof WebAssembly.RuntimeError)) throw error; status = 'trap'; }
    runs.push([status, Buffer.concat(output).toString('base64')]);
  }
  results.push(runs);
}
console.log(JSON.stringify(results));
'''


def native_runs(program, count):
    """[(status, output)] of a native program for each choice. A sanitizer report counts as its own status."""
    runs = []
    for which in range(count):
        done = subprocess.run([str(program)], input=bytes([which]), capture_output=True, timeout=60,
                              env={**os.environ, 'ASAN_OPTIONS': f'detect_leaks=0', 'UBSAN_OPTIONS': 'print_stacktrace=0'})
        report = next((line for line in done.stderr.decode(errors='replace').splitlines()
                       if 'runtime error' in line or 'ERROR: AddressSanitizer' in line and 'ILL' not in line and 'TRAP' not in line), None)
        runs.append((report or ('trap' if done.returncode else 'done'), done.stdout.decode()))
    return runs


class Spread:
    """A number k from 0 to 4095 as a value of an integer type: far from zero, and in 8 bits as the rest of a division."""
    def __init__(self, ty):
        (low, high), self.ty = RANGE[ty], ty
        self.rest = high - low + 1 if low == 0 and high < 256 else high + 1 if high < 256 else 0
        self.step, self.high = high // 4096, high

    def write(self, k):
        """The text, from a number or from the text of one."""
        if self.rest: return f'{k % self.rest} as {self.ty}' if type(k) is int else f'(({k}) % {self.rest}) as {self.ty}'
        k = k if type(k) is int else f'({k})'
        return f'{k} as {self.ty} * -{self.step}' if self.ty[0] == 'i' else f'{self.high} - {k} as {self.ty}'

    def held(self, k): return k % self.rest if self.rest else k * -self.step if self.ty[0] == 'i' else self.high - k

    def read(self, x):
        """The text that gives kept(k) back as an i32."""
        return f'{x} as i32' if self.rest else f'({x} / -{self.step}) as i32' if self.ty[0] == 'i' else f'({self.high} - {x}) as i32'

    def kept(self, k): return k % self.rest if self.rest else k


SPREAD = {ty: Spread(ty) for ty in WIDTH}


def modules_of(source):
    """[(file, text)] of a program: "//// name" starts the text of another module; the entry comes first."""
    entry, *others = source.split('\n//// ')
    return [('main.crk', entry), *((name, text) for name, _, text in (other.partition('\n') for other in others))]


def run_all(source, count, folder, backends=('native', 'release', 'clang-wasm', 'direct-wasm'), steps=5_000_000):
    """{backend: [(status, output) for each choice]}."""
    from tools.checks.conformance import checked
    from tools.checks.fuzz_differential import interpret
    from crank_lang.backends.c.backend import CBackend, build
    from crank_lang.backends.c.native_build import host_target
    from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
    folder = Path(folder)
    path = folder / 'main.crk'
    for name, text in modules_of(source): (folder / name).write_text(text, encoding='utf-8')
    typed, results = checked(path), {}
    found = [interpret(typed, bytes([which]), steps=steps) for which in range(count)]
    results['interpreter'] = [('trap' if r['status'] == 'trap' else 'done', r['output'].decode()) for r in found]
    target = host_target()
    vectors = {f'experimental_{name}': True for name in ('narrow_add', 'narrow_compare', 'wide_compare', 'add32', 'add64', 'simd_int')}
    for name, options in (('native', {}), ('vectors', vectors)):  # plain C, and C with the vectors of a hosted native build
        if name not in backends: continue
        code, program, emitter = folder / f'{name}.c', folder / name, CBackend(typed, **options)
        if options: emitter._native_simd = True
        code.write_text(emitter.generate()[0], encoding='utf-8')
        subprocess.run(['clang', '-g', '-O1', '-fsanitize=address,undefined', '-fno-sanitize-recover=undefined', '-w',
                        *(['-DUNI_NATIVE_SIMD=1'] if options else []), *target.link_options(),
                        *target.math_library(), '-o', str(program), str(code)], check=True, capture_output=True, timeout=600)
        results[name] = native_runs(program, count)
    if 'release' in backends:
        build(typed, folder / 'release', target='native', optimize=True)
        results['release'] = native_runs(folder / 'release' / target.program_name, count)
    modules = [name for name in ('clang-wasm', 'direct-wasm') if name in backends]
    if 'clang-wasm' in modules: build(typed, folder / 'clang-wasm', target='wasm', optimize=True)
    if 'direct-wasm' in modules: build_direct(typed, folder / 'direct-wasm')
    if modules:
        runner = folder / 'runner.mjs'
        runner.write_text(RUNNER, encoding='utf-8')
        done = subprocess.run(['node', str(runner), (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), str(count), *(str(folder / m) for m in modules)],
                              check=True, capture_output=True, timeout=300)
        for name, runs in zip(modules, json.loads(done.stdout)):
            results[name] = [(status, base64.b64decode(output).decode()) for status, output in runs]
    return results


def first_difference(got, wanted):
    """Where a printed text leaves the wanted one."""
    for at, (a, b) in enumerate(zip(got.splitlines() + ['(end)'], wanted.splitlines() + ['(end)'])):
        if a != b: return f'line {at}: {a!r}, the model says {b!r}'
    return 'same output'


def differences(source, output, before, folder, **options):
    """What each backend does otherwise than the model, one line for each case."""
    found = []
    for backend, runs in run_all(source, 1 + len(before), folder, **options).items():
        for which, ((status, printed), wanted) in enumerate(zip(runs, [output, *before])):
            expected = 'trap' if which else 'done'
            if (status, printed) == (expected, wanted): continue
            found.append(f'{backend}, choice {which}: {status}, the model says {expected}; {first_difference(printed, wanted)}')
    return found


def reduced(source, backend, seconds):
    """The program without the lines and blocks that the difference between a backend and the interpreter does not need."""
    from crank_lang.frontend.frontend import Fault
    end = time.monotonic() + seconds

    def differs(lines):
        """How the backend differs: the start of its status."""
        with tempfile.TemporaryDirectory() as folder:
            try: runs = run_all('\n'.join(lines) + '\n', 1, folder, backends=(backend,), steps=2_000_000)
            except (Fault, OSError, ValueError, RecursionError, subprocess.SubprocessError): return None
        wanted = runs['interpreter'][0]
        return runs[backend][0][0][:40] if wanted[0] == 'done' and runs[backend][0] != wanted else None

    def without(lines):
        size = max(1, len(lines) // 2)
        while size:
            for start in range(0, len(lines), size): yield lines[:start] + lines[start + size:]
            size //= 2
        for start, line in enumerate(lines):
            if not line.endswith('{'): continue
            depth = 0
            for stop in range(start, len(lines)):
                depth += lines[stop].count('{') - lines[stop].count('}')
                if depth <= 0: break
            yield lines[:start] + lines[stop + 1:]
            yield lines[:start] + lines[start + 1:stop] + lines[stop + 1:]

    lines = [line for line in source.splitlines() if line.strip()]
    how, going = differs(lines), True
    while how and going:
        going = False
        for smaller in without(lines):
            if time.monotonic() > end: break
            if differs(smaller) == how:
                lines, going = smaller, True
                break
    return '\n'.join(lines) + '\n' if how else None


def whole_programs(generate, description, argv=None, backends=('native', 'release', 'clang-wasm', 'direct-wasm'), problems=None):
    """The command line of a generator whose generate(seed) returns (source, output), or whose
    generate(seed) returns the source and problems(seed, folder, backends) what is wrong with it."""
    parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seeds', default='0:20')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--show', action='store_true', help='print the program of the seed and stop')
    parser.add_argument('--backends', default=','.join(backends), help='beside the interpreter, which always runs')
    parser.add_argument('--folder', help='where the programs are built (default: the folder for temporary files)')
    args = parser.parse_args(argv)
    low, high = (args.seed, args.seed + 1) if args.seed is not None else map(int, args.seeds.split(':'))
    if args.show:
        print(generate(low) if problems else generate(low)[0], end='')
        return 0
    failed, chosen = 0, tuple(filter(None, args.backends.split(',')))
    for seed in range(low, high):
        with tempfile.TemporaryDirectory(dir=args.folder) as folder:
            try: found = problems(seed, folder, chosen) if problems else differences(*generate(seed), [], folder, backends=chosen)
            except Exception as error: found = [f'{type(error).__name__}: {getattr(error, "stderr", None) or error}'[:1500]]
        failed += bool(found)
        for line in found: print(f'seed {seed}: {line}', flush=True)
    print(f'{high - low} programs, {failed} programs with a problem')
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seeds', default='0:10')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--show', action='store_true', help='print the program of the seed and stop')
    parser.add_argument('--backends', default='native,release,clang-wasm,direct-wasm')
    parser.add_argument('--folder', help='where the programs are built (default: the folder for temporary files)')
    args = parser.parse_args(argv)
    low, high = (args.seed, args.seed + 1) if args.seed is not None else map(int, args.seeds.split(':'))
    if args.show:
        print(generate(low)[0], end='')
        return 0
    failed = calls = traps = 0
    for seed in range(low, high):
        source, output, before = generate(seed)
        calls, traps = calls + output.count('\nf') + 1, traps + len(before)
        with tempfile.TemporaryDirectory(dir=args.folder) as folder:
            try: found = differences(source, output, before, folder, backends=tuple(args.backends.split(',')))
            except Exception as error: found = [f'{type(error).__name__}: {getattr(error, "stderr", None) or error}'[:1500]]
        failed += bool(found)
        for line in found: print(f'seed {seed}: {line}', flush=True)
    print(f'{high - low} programs, {calls} calls that return, {traps} that trap, {failed} programs with a problem')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
