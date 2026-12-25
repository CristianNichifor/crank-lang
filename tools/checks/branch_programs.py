#!/usr/bin/env python3
"""Random programs that reach one place again in other branches, compared with a Python model.

    python3 tools/checks/branch_programs.py --seeds 0:60
    python3 tools/checks/branch_programs.py --seed 7 --show

An emitter keeps values for later use: the address of an element, the data and the length of a
slice, the fact that an index is below a length, the range of a number, a masked index. Each
function here uses few places (fixed arrays, slices, buffers, arrays in records in buffers) and
few indexes, and reads and writes them in the arms of if, match, catch, `and`, `or`, loops with
break and continue, and after those. In between, the index, the slice or the buffer changes.

The model runs the same statements on Python lists. Some calls have an index outside a length:
those trap, each as the only call of a run. The output before a trap is compared too.
"""
import argparse
from pathlib import Path
import random
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.integer_types import INTEGER_TYPES  # noqa: E402
from tools.checks import number_programs  # noqa: E402

SIZE = 4  # of each fixed array and, before a call changes it, of each buffer
FUNCTIONS, CALLS, TRAPS = 8, 14, 10
TYPES = tuple(name for name in INTEGER_TYPES if name != 'i8')  # which has no room for a sum of two elements
PRELUDE = '''import "base:mem"
import "core:host"
import "core:io"
error E { include mem.Error, include io.Error, Odd = "odd" }
enum Step { Low(ELEMENT), Pair { at: usize, n: ELEMENT }, Skip }
type Row { head: ELEMENT, c: [4]ELEMENT }
type Rec { a: [4]ELEMENT, m: [4][4]ELEMENT, row: Row }
CHOSEN
fn odd(n: usize) -> E!usize {
    if n % 2 == 1 { fail E.Odd }
    return n
}
fn touch(x: mut []ELEMENT, i: usize) -> ELEMENT {
    if i < x.len { x[i] = (x[i] + 5) % 97 }
    return (i % 97) as ELEMENT
}
fn next(i: mut usize) -> bool {
    i += 1
    return i % 2 == 0
}
'''.replace('CHOSEN', number_programs.CHOSEN)


class Trap(Exception): pass
class Break(Exception): pass
class Continue(Exception): pass


class Return(Exception):
    def __init__(self, value): self.value = value


class Slice:
    """A view: the list, where it starts and how long it is."""
    def __init__(self, items, start, size): self.items, self.start, self.size = items, start, size

    def part(self, low, high):
        if not low <= high <= self.size: raise Trap
        return Slice(self.items, self.start + low, high - low)


def element(sequence, i):
    size = sequence.size if type(sequence) is Slice else len(sequence)
    if not 0 <= i < size: raise Trap
    return (sequence.items, sequence.start + i) if type(sequence) is Slice else (sequence, i)


class Function:
    """One function: its text, and `body`, which runs on a dict of variables."""

    def __init__(self, rng, name, ty):
        self.rng, self.name, self.ty, self.names, self.loops, self.views = rng, name, ty, 0, [], ['w']
        # A function has a few favourite places and indexes, so that branches meet in them.
        self.places = rng.sample(('x', 'x', 'y', 'v', 'b', 'r.a', 'r.m', 'r.row.c', 'rows', 'w'), 3)
        if not set(self.places) & {'x', 'y', 'r.a', 'r.m'}: self.places[0] = 'x'
        self.indexes = rng.sample(('s', 't', 's + 1', 's & 3', '(u & 3) as usize', 's % 4', 't - 1', 't + 1'), 2)
        lines, self.body = self.block(3, rng.randint(3, 5))
        guard, bound = [], None
        if rng.random() < .55:
            index, ev = self.index()
            limit = rng.choice((SIZE, SIZE, 'x.len'))
            guard, bound = [f'    if {index} >= {limit} {{ return 96 }}'], ev
        tail, self.last = self.value()
        self.guard = bound
        self.text = '\n'.join([
            f'fn {name}(x: mut [4]{ty}, v: mut []{ty}, view: []{ty}, b: mut Buffer({ty}), r: mut Rec, rows: mut Buffer(Row), first: usize, second: usize, flag: bool, step: Step) -> E!{ty} {{',
            '    mut s = first', '    mut t = second', '    mut u = (first + second) as u32', '    let w = view',
            f'    mut y = [4]{ty} {{ 11, 12, 13, 14 }}', *guard, *indented(lines), f'    return {tail}', '}', ''])

    def run(self, env):
        try:
            if self.guard is not None and self.guard(env) >= SIZE: return 96
            self.body(env)
            return self.last(env)
        except Return as done: return done.value

    # Expressions: (text, function of the variables).
    def index(self):
        r = self.rng
        if self.loops and r.random() < .35:
            name = r.choice(self.loops)
            return name, lambda e: e[name]
        text = r.choice(self.indexes) if r.random() < .85 else r.choice(('0', '1', '3'))

        def minus(e):
            if e['t'] < 1: raise Trap
            return e['t'] - 1
        return text, {'s': lambda e: e['s'], 't': lambda e: e['t'], 's + 1': lambda e: e['s'] + 1, 't + 1': lambda e: e['t'] + 1,
                      's & 3': lambda e: e['s'] & 3, '(u & 3) as usize': lambda e: e['u'] & 3, 's % 4': lambda e: e['s'] % 4,
                      't - 1': minus, '0': lambda e: 0, '1': lambda e: 1, '3': lambda e: 3}[text]

    def view(self): return self.views[-1] if self.rng.random() < .7 else self.rng.choice(self.views)

    def place(self, write=False):
        """(text, function that gives the list and the position)."""
        name = self.rng.choice(self.places) if self.rng.random() < .9 else self.rng.choice(('x', 'y', 'v', 'r.a'))
        if write and name == 'w': name = 'x'
        if name == 'w': name = self.view()
        text, at = self.index()
        if name in {'r.m', 'rows'}:
            inner, second = self.index()
            if name == 'r.m': return f'r.m[{text}][{inner}]', lambda e: element(element_of(e['r.m'], at(e)), second(e))
            return f'rows[{text}].c[{inner}]', lambda e: element(element_of(e['rows'], at(e)), second(e))
        return f'{name}[{text}]', lambda e: element(e[name], at(e))

    def read(self):
        text, at = self.place()

        def value(e):
            items, i = at(e)
            return items[i]
        return text, value

    def value(self, depth=1):
        r, roll = self.rng, self.rng.random()
        if roll < .12:
            n = r.randrange(97)
            return str(n), lambda e: n
        if depth and roll < .5:
            (one, first), (two, second) = self.value(0), self.value(0)
            if one.isdigit() and two.isdigit(): return self.read()
            return f'({one} + {two}) % 97', lambda e: (first(e) + second(e)) % 97
        return self.read()

    def condition(self, depth=1):
        r, roll = self.rng, self.rng.random()
        if depth and roll < .4:
            (one, first), (two, second) = self.condition(0), self.condition(depth - 1)
            if r.random() < .6: return f'{one} and {two}', lambda e: first(e) and second(e)
            return f'({one} or {two})', lambda e: first(e) or second(e)
        if roll < .65:
            seen = self.view()
            (text, at), (name, limit) = self.index(), r.choice((('4', 4), ('4', 4), ('x.len', 4), ('v.len', 'v'), ('b.len', 'b'), (f'{seen}.len', seen), ('t', 't')))
            if text.isdigit(): text, at = 's', lambda e: e['s']
            low = r.random() < .7

            def compare(e):
                i, bound = at(e), limit if type(limit) is int else e['t'] if limit == 't' else e[limit].size if type(e[limit]) is Slice else len(e[limit])
                return i < bound if low else i >= bound
            shown = f'({text})' if '&' in text else text
            return f'{shown} {"<" if low else ">="} {name}', compare
        if roll < .75: return 'flag', lambda e: e['flag']
        if roll < .8:
            name = r.choice('st')

            def step(e):
                e[name] += 1
                return e[name] % 2 == 0
            return f'next(mut {name})', step
        (text, value), n = self.read(), r.randrange(60)
        return f'{text} > {n}', lambda e: value(e) > n

    # Statements: (lines, function that runs them).
    def block(self, depth, count):
        lines, steps, seen = [], [], len(self.views)
        for _ in range(count):
            text, step = self.statement(depth)
            lines += text
            steps.append(step)
        del self.views[seen:]

        def run(e):
            for step in steps: step(e)
        return lines, run

    def statement(self, depth):
        r = self.rng
        kinds = ['store'] * 5 + ['add'] * 3 + ['keep'] * 3 + ['index', 'index', 'slice', 'push', 'touch', 'swap', 'row']
        if depth: kinds += ['if'] * 7 + ['match'] * 3 + ['catch'] * 2 + ['for'] * 2 + ['while'] * 2 + ['leave']
        return getattr(self, 'do_' + r.choice(kinds))(depth)

    def do_store(self, depth):
        (place, at), (text, value) = self.place(True), self.value()

        def run(e):
            n = value(e)
            items, i = at(e)
            items[i] = n
        return [f'{place} = {text}'], run

    def do_add(self, depth):
        (place, at), n = self.place(True), self.rng.randint(1, 60)

        def run(e):
            items, i = at(e)
            items[i] = (items[i] + n) % 97
        return [f'{place} = ({place} + {n}) % 97'], run

    def do_keep(self, depth):
        (text, value), (place, at) = self.read(), self.place(True)
        self.names += 1

        def run(e):
            n = value(e)
            items, i = at(e)
            items[i] = (items[i] + n) % 97
        return [f'let k{self.names} = {text}', f'{place} = ({place} + k{self.names}) % 97'], run

    def do_index(self, depth):
        name, how = self.rng.choice('st'), self.rng.choice(('+ 1', '% 4', '/ 2', '= other', '+ 2'))
        if how == '= other':
            other = 't' if name == 's' else 's'
            return [f'{name} = {other}'], lambda e: e.__setitem__(name, e[other])
        change = {'+ 1': lambda n: n + 1, '+ 2': lambda n: n + 2, '% 4': lambda n: n % 4, '/ 2': lambda n: n // 2}[how]
        return [f'{name} = {name} {how}'], lambda e: e.__setitem__(name, change(e[name]))

    def do_slice(self, depth):
        """A view of a part of another one, up to the end of the block."""
        source, low = self.view(), self.rng.choice((0, 1, 1))
        high, cut = self.rng.choice((('len', None), ('len - 1', None), ('2', 2)))
        self.names += 1
        name = f'w{self.names}'
        self.views.append(name)

        def run(e):
            size = e[source].size
            if high == 'len - 1' and size == 0: raise Trap
            e[name] = e[source].part(low, size if high == 'len' else size - 1 if cut is None else cut)
        return [f'let {name} = {source}[{low}..{high if cut else f"{source}.{high}"}]'], run

    def do_push(self, depth):
        n = self.rng.randrange(97)
        if self.rng.random() < .6: return [f'try buffer.push(mut b, {n})'], lambda e: e['b'].append(n)
        return ([f'try buffer.push(mut rows, Row {{ head: 1, c: [4]{self.ty} {{ repeat {n} }} }})'], lambda e: e['rows'].append([n] * 4))

    def do_touch(self, depth):
        name = self.rng.choice(('x[0..4]', 'x[1..3]', 'v', 'y[0..4]', 'b[0..b.len]'))
        text, at = self.index()
        (place, where) = self.place(True)

        def run(e):
            whole = {'x': e['x'], 'y': e['y'], 'v': e['v'], 'b': e['b']}[name[0]]
            seen = whole if type(whole) is Slice else Slice(whole, 0, len(whole))
            if name == 'x[1..3]': seen = seen.part(1, 3)
            i = at(e)
            if i < seen.size:
                items, k = element(seen, i)
                items[k] = (items[k] + 5) % 97
            items, k = where(e)
            items[k] = i % 97
        self.names += 1
        return [f'let k{self.names} = touch(mut {name}, {text})', f'{place} = k{self.names}'], run

    def do_swap(self, depth):
        """A whole array at once: nothing kept from before is right after it."""
        name, n = self.rng.choice(('x', 'y', 'r.a', 'r.row.c')), self.rng.randrange(90)
        if self.rng.random() < .3 and name != 'x':
            def copy(e): e[name][:] = e['x']
            return [f'{name} = x'], copy

        def run(e): e[name][:] = [n, n + 1, n + 2, n + 3]
        return [f'{name} = [4]{self.ty} {{ {n}, {n + 1}, {n + 2}, {n + 3} }}'], run

    def do_row(self, depth):
        text, at = self.index()

        def run(e): element_of(e['rows'], at(e))[:] = e['r.row.c']
        return [f'rows[{text}].c = r.row.c'], run

    def do_if(self, depth):
        lines, arms = [], []
        for i in range(self.rng.choice((1, 1, 1, 2))):
            text, condition = self.condition()
            body, run = self.block(depth - 1, self.rng.randint(1, 3))
            lines += [f'{"} else " if i else ""}if {bare(text)} {{', *indented(body)]
            arms.append((condition, run))
        if self.rng.random() < .75:
            body, run = self.block(depth - 1, self.rng.randint(1, 3))
            lines += ['} else {', *indented(body)]
            arms.append((lambda e: True, run))

        def choose(e):
            for condition, run in arms:
                if condition(e): return run(e)
        return [*lines, '}'], choose

    def do_match(self, depth):
        bodies = [self.block(depth - 1, self.rng.randint(1, 2)) for _ in range(3)]
        (low, at), (pair, there) = self.place(True), self.place(True)
        lines = ['match step {', '    Step.Low(n) {', f'        {low} = n', *indented(indented(bodies[0][0])), '    }',
                 '    Step.Pair { at: k, n: m } {', '        s = k', f'        {pair} = m', *indented(indented(bodies[1][0])), '    }',
                 '    Step.Skip {', *indented(indented(bodies[2][0])), '    }', '}']

        def run(e):
            kind, *data = e['step']
            if kind == 1: e['s'] = data[0]
            if kind < 2:
                items, i = (there if kind else at)(e)
                items[i] = data[-1]
            bodies[kind][1](e)
        return lines, run

    def do_catch(self, depth):
        """The body of a catch leaves the function or gives an index; both places go on in it."""
        (text, at), (place, where) = self.index(), self.place(True)
        n = self.rng.randrange(97)
        self.names += 1
        name = f'g{self.names}'
        if self.rng.random() < .5:
            body, run = self.block(0, 1)
            leave, value = self.read()
            lines = [f'let {name} = odd({text}) catch |_e| {{', *indented(body), f'    return {leave}', '}', f's = {name}', f'{place} = {n}']

            def leaving(e):
                i = at(e)
                if i % 2:
                    run(e)
                    raise Return(value(e))
                e['s'] = i
                items, k = where(e)
                items[k] = n
            return lines, leaving
        other = self.rng.randrange(4)

        def given(e):
            i = at(e)
            e['s'] = other if i % 2 else i
            items, k = where(e)
            items[k] = n
        return [f'let {name} = odd({text}) catch {other}', f's = {name}', f'{place} = {n}'], given

    def leaving(self, depth):
        """The body of a loop, sometimes with a break or a continue in a branch before its end."""
        first, run_first = self.block(depth - 1, self.rng.randint(0, 2))
        last, run_last = self.block(depth - 1, self.rng.randint(1, 2))
        text, condition = self.condition()
        inside, run_inside = self.block(0, self.rng.randint(0, 1))
        out = self.rng.choice((Break, Continue))

        def run(e):
            run_first(e)
            if condition(e):
                run_inside(e)
                raise out
            run_last(e)
        return [*first, f'if {bare(text)} {{', *indented(inside), f'    {"break" if out is Break else "continue"}', '}', *last], run

    def do_for(self, depth):
        self.names += 1
        name, high = f'at{self.names}', self.rng.choice((4, 4, 3, 5, 'x.len', 'v.len', 'w.len'))
        self.loops.append(name)
        body, step = self.leaving(depth)
        self.loops.pop()

        def run(e):
            for i in range({'x.len': 4, 'v.len': e['v'].size, 'w.len': e['w'].size}.get(high, high)):
                e[name] = i
                try: step(e)
                except Continue: continue
                except Break: break
        return [f'for {name} in 0..{high} {{', *indented(body), '}'], run

    def do_while(self, depth):
        self.names += 1
        name, high = f'count{self.names}', self.rng.randint(1, 5)
        self.loops.append(name)
        body, step = self.leaving(depth)
        self.loops.pop()

        def run(e):
            e[name] = 0
            while e[name] < high:
                e[name] += 1
                try: step(e)
                except Continue: continue
                except Break: break
        return [f'mut {name}: usize = 0', f'while {name} < {high} {{', f'    {name} += 1', *indented(body), '}'], run

    def do_leave(self, depth):
        (text, condition), (value, result) = self.condition(), self.value()

        def run(e):
            if condition(e): raise Return(result(e))
        return [f'if {bare(text)} {{ return {value} }}'], run


def element_of(rows, i):
    items, k = element(rows, i)
    return items[k]


def bare(text): return text[1:-1] if text.startswith('(') and text.endswith(')') and matched(text) else text


def matched(text):
    """Whether the first parenthesis closes at the end."""
    depth = 0
    for at, c in enumerate(text):
        depth += (c == '(') - (c == ')')
        if not depth: return at == len(text) - 1
    return False


def indented(lines): return ['    ' + line for line in lines]


def state():
    b, view, v = [21, 22, 23, 24], [31, 32, 33, 34, 35], [41, 42, 43, 44]
    return {'x': [1, 2, 3, 4], 'y': [11, 12, 13, 14], 'v': Slice(v, 0, 4), 'view': Slice(view, 0, 5), 'w': Slice(view, 0, 5), 'b': b,
            'r.a': [51, 52, 53, 54], 'r.m': [[61 + i * 4 + k for k in range(4)] for i in range(4)], 'r.row.c': [81, 82, 83, 84],
            'rows': [[85, 86, 87, 88], [89, 90, 91, 92]]}


def shown(result, e):
    """What a call prints: its result, then each element that it could reach."""
    fixed = [*e['x'], *e['v'].items, *e['r.a'], *(n for row in e['r.m'] for n in row), *e['r.row.c']]
    return '\n'.join([str(result), ' '.join(map(str, fixed)), *map(str, e['b']), *(' '.join(map(str, row)) for row in e['rows'])]) + '\n'


def array(ty, numbers): return f'[4]{ty} {{ {", ".join(map(str, numbers))} }}'


def caller(fn, ty):
    """The function that makes the places, calls fn and prints them."""
    e = state()
    fixed = [*(f'{name}[{i}]' for name in ('x', 'v', 'r.a') for i in range(4)), *(f'r.m[{i}][{k}]' for i in range(4) for k in range(4)),
             *(f'r.row.c[{i}]' for i in range(4))]
    rows = [f'try buffer.push(mut rows, Row {{ head: 1, c: {array(ty, row)} }})' for row in e['rows']]
    return '\n'.join([f'fn run_{fn.name}(s: usize, t: usize, flag: bool, step: Step) -> E!void {{', *indented([
        'mut heap = system_allocator()', f'mut x = {array(ty, e["x"])}', f'mut v = {array(ty, e["v"].items)}',
        f'let view = [5]{ty} {{ {", ".join(map(str, e["view"].items))} }}', f'mut b = try buffer.reserve({ty}, mut heap, 4)',
        *(f'try buffer.push(mut b, {n})' for n in e['b']), 'mut rows = try buffer.reserve(Row, mut heap, 2)', *rows,
        f'mut r = Rec {{ a: {array(ty, e["r.a"])}, m: [4][4]{ty} {{ {", ".join(array(ty, row) for row in e["r.m"])} }}, row: Row {{ head: 1, c: {array(ty, e["r.row.c"])} }} }}',
        f'let got = try {fn.name}(mut x, mut v[0..4], view[0..5], mut b, mut r, mut rows, s, t, flag, step)',
        f'print("{fn.name}")', 'print(got)', f'print({", ".join(fixed)})', 'for i in 0..b.len { print(b[i]) }',
        'for i in 0..rows.len { print(rows[i].c[0], rows[i].c[1], rows[i].c[2], rows[i].c[3]) }']), '}', ''])


def generate(seed):
    """(source, output of the calls that return, [output of a run that traps])."""
    rng = random.Random(f'branches:{seed}')
    ty = rng.choice(TYPES)
    functions = [Function(rng, f'f{i}', ty) for i in range(FUNCTIONS)]
    good, bad, output = [], [], ''
    for fn in functions:
        returned = trapped = 0
        for _ in range(CALLS * 3):
            s, t, flag, kind = rng.choice((0, 1, 2, 3, 3, 4, 5)), rng.choice((0, 1, 2, 3, 3, 4)), rng.random() < .5, rng.randrange(3)
            n, k = rng.randrange(97), rng.randrange(5)
            step, text = (((0, n), f'Step.Low({n})'), ((1, k, n), f'Step.Pair {{ at: {k}, n: {n} }}'), ((2,), 'Step.Skip'))[kind]
            call = f'try run_{fn.name}({s}, {t}, {str(flag).lower()}, {text})'
            e = {**state(), 's': s, 't': t, 'u': s + t, 'flag': flag, 'step': step}
            try: result = fn.run(e)
            except Trap:
                if trapped < 3 and len(bad) < TRAPS:
                    trapped += 1
                    bad.append(call)
                continue
            if returned == CALLS: continue
            returned += 1
            good.append(call)
            output += f'{fn.name}\n' + shown(result, e)
    main = ['fn main(all: host.Host) -> E!void {', '    let which = chosen(move all)', '    if which == 0 {', *indented(indented(good)), '    }',
            *(f'    if which == {i} {{ print("before") {call} print("after") }}' for i, call in enumerate(bad, 1)), '}', '']
    source = '\n'.join([PRELUDE.replace('ELEMENT', ty), *(part for fn in functions for part in (fn.text, caller(fn, ty))), *main])
    return source, output, ['before\n'] * len(bad)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seeds', default='0:10')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--show', action='store_true', help='print the program of the seed and stop')
    parser.add_argument('--backends', default='native,release,clang-wasm,direct-wasm', help='beside the interpreter, which always runs')
    parser.add_argument('--folder', help='where the programs are built (default: the folder for temporary files)')
    args = parser.parse_args(argv)
    low, high = (args.seed, args.seed + 1) if args.seed is not None else map(int, args.seeds.split(':'))
    if args.show:
        print(generate(low)[0], end='')
        return 0
    failed = calls = traps = 0
    for seed in range(low, high):
        source, output, before = generate(seed)
        calls, traps = calls + sum(line.startswith('f') for line in output.splitlines()), traps + len(before)
        with tempfile.TemporaryDirectory(dir=args.folder) as folder:
            try: found = number_programs.differences(source, output, before, folder, backends=tuple(filter(None, args.backends.split(','))))
            except Exception as error: found = [f'{type(error).__name__}: {getattr(error, "stderr", None) or error}'[:1500]]
        failed += bool(found)
        for line in found: print(f'seed {seed}: {line}', flush=True)
    print(f'{high - low} programs, {calls} calls that return, {traps} that trap, {failed} programs with a problem')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
