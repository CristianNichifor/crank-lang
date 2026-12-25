#!/usr/bin/env python3
"""Random programs that pass, forward and store closures, compared with a Python model.

    python3 tools/checks/closure_programs.py --seeds 0:300
    python3 tools/checks/closure_programs.py --seed 7 --show

A closure captures numbers and a record by copy, ref or mut and goes to functions that call
it, forward it, call it for a loop or are recursive or generic; some have locals and functions
with the names that the compiler gives to captures and copies. Arguments change the captured
variables before and after the literal. Closures of an arena are called later, also through a
function and from an array. Closures that own values with a Cleanup impl lie in a record beside
references to values outside it, or in an enum whose arm two variants share; each allocation fails
once there, with an error that carries data. A case that the checker refuses is counted by its code.
"""
import argparse
import collections
from pathlib import Path
import random
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks.record_programs import Failed, Scope, World  # noqa: E402
from tools.checks.task_sharing import first_difference, indented, refusal  # noqa: E402

TOGETHER = 11  # accepted cases built as one program: closures of one signature share its enum, dispatcher and destruction
PRIME = 9973
EXPECTED = {'E112', 'E172'}  # the closure and another argument reach one variable
PRELUDE = '''import "base:cleanup"
import "base:mem"
error Low { Spent { at: i32, odd: bool } = "spent", include mem.Error }
error E { include Low, include mem.ArenaError }
type Loud { id: i32, data: Buffer(u8) }
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Self) { print("drop", self.id, self.data[0]) } }
fn bytes(n: i32, p: mut i32) -> Low!Buffer(u8) {
    p -= 1
    if p == 0 { fail Low.Spent { at: n, odd: n % 2 == 1 } }
    mut heap = system_allocator()
    return try buffer.fill(mut heap, 3, (n % 251) as u8)
}
fn loud(n: i32, p: mut i32) -> Low!Loud { return Loud { id: n, data: try bytes(n, mut p) } }
fn failed(e: E) {
    match e {
        E.Spent { at, odd } { print("spent", at, odd) }
        _ { print(error_name(e)) }
    }
}
type P { a: i64, b: i64 }
fn step(x: mut i64) -> i64 {
    x = (x * 2 + 1) % 9973
    return x
}
fn closure1__case_0(n: i64) -> i64 { return 5555 }
fn apply__closure1(n: i64) -> i64 { return 6666 }
fn f__a(n: i64) -> i64 { return 7777 }
fn apply(f: ref fn(i64) -> i64, n: i64) -> i64 { return f(n) }
fn twice(f: ref fn(i64) -> i64, n: i64) -> i64 { return f(f(n)) }
fn late(n: i64, f: ref fn(i64) -> i64) -> i64 { return (f(n) + n) % 9973 }
fn both(f: ref fn(i64) -> i64, n: i64, g: ref fn(i64) -> i64, m: i64) -> i64 { return (f(n) * 3 + g(m) + f(m)) % 9973 }
fn passed(f: ref fn(i64) -> i64, n: i64) -> i64 { return (apply(f, n) * 2 + twice(f, 1)) % 9973 }
fn hidden(f: ref fn(i64) -> i64, n: i64) -> i64 {
    let f__b: i64 = 11
    mut sum: i64 = f__a(n)
    for f__c in 0 as i64..3 { sum += f(f__c + n) + f__b }
    return sum % 9973
}
fn generic(comptime T: Type, f: ref fn(T) -> T, n: T) -> T { return f(n) }
fn down(f: ref fn(i64) -> i64, n: i64) -> i64 {
    if n % 4 == 0 { return f(n) }
    return (down(f, n - 1) + f(n)) % 9973
}
fn owned(f: ref own fn(i64) -> i64, n: i64) -> i64 { return (f(n) + f(2)) % 9973 }
'''


def step(e, name):
    e[name] = (e[name] * 2 + 1) % PRIME
    return e[name]


def hidden(f, n):
    total = 7777
    for i in range(3): total += f(i + n) + 11
    return total % PRIME


def down(f, n): return f(n) if n % 4 == 0 else (down(f, n - 1) + f(n)) % PRIME


# Sums are written in the order in which the program evaluates them: a mut capture makes it matter.
TEMPLATES = {
    'apply': ('fn', lambda f, n: f(n)), 'twice': ('fn', lambda f, n: f(f(n))), 'late': ('nf', lambda n, f: (f(n) + n) % PRIME),
    'both': ('fnfn', lambda f, n, g, m: (f(n) * 3 + g(m) + f(m)) % PRIME), 'hidden': ('fn', hidden), 'down': ('fn', down),
    'passed': ('fn', lambda f, n: (f(n) * 2 + f(f(1))) % PRIME), 'generic': ('fn', lambda f, n: f(n))}
NAMES = ('a', 'b', 'c', 'p.a', 'p.b')


class Owning:
    """A closure of an arena that takes its captures along, made by a function of its own."""
    def __init__(self, rng, name, n, depth=1):
        self.name, self.n, self.factor = name, n, rng.randint(1, 5)
        self.taken = ('x: i64', 'i64') if depth else ('x: i64, _y: i64', 'i64, i64')  # a closure owns none of its own signature
        self.form = rng.choice(('number', 'loud', 'loud', 'two', 'bytes', *(('closure', 'closure') if depth else ())))
        self.inner = Owning(rng, name + 'i', n + 3, 0) if self.form == 'closure' else None

    def text(self):
        made, captured, extra = {
            'number': ([], 'copy n', '0'), 'loud': (['let l = try loud(n, mut p)'], 'move l, copy n', 'l.id as i64 + l.data[2] as i64'),
            'two': (['let l = try loud(n, mut p)', 'let m = try loud(n + 1, mut p)'], 'move l, copy n, move m', 'l.id as i64 + m.data[1] as i64'),
            'bytes': (['let b = try bytes(n, mut p)'], 'copy n, move b', 'b[0] as i64'),
            'closure': ([f'let g = try {self.name}i(mut space, n + 3, mut p)', 'let l = try loud(n, mut p)'], 'move g, move l, copy n', 'g(x, 1) + l.id as i64')}[self.form]
        body = [*made, f'return try closure_in(mut space, fn [{captured}]({self.taken[0]}) -> i64 {{ return x * {self.factor} + n as i64 + {extra} }})']
        head = f'fn {self.name}(space: mut Arena, n: i32, p: mut i32) -> E!own fn({self.taken[1]}) -> i64 {{'
        return [*(self.inner.text() if self.inner else []), head, *indented(body), '}']

    def parts(self, world):
        """The (make, end) of what it owns, in the order in which it is made."""
        def one(n, loud): return lambda: world.own(n), lambda: world.out.append(f'drop {n} {n % 251}') if loud else None
        if self.inner: return [(lambda: self.inner.make(world), lambda: self.inner.end(world)), one(self.n, True)]
        return {'number': [], 'loud': [one(self.n, True)], 'two': [one(self.n, True), one(self.n + 1, True)], 'bytes': [one(self.n, False)]}[self.form]

    def make(self, world): world.make(self.parts(world))

    def end(self, world):
        for _, end in reversed(self.parts(world)): end()

    def call(self, x):
        extra = {'number': 0, 'loud': self.n + self.n % 251, 'two': self.n + (self.n + 1) % 251, 'bytes': self.n % 251}
        return x * self.factor + self.n + (self.inner.call(x) + self.n if self.inner else extra[self.form])


class Holder:
    """A record of closures and owners beside references, or an enum of two variants with one arm, in a function of its own."""
    def __init__(self, rng, name):
        self.name, self.arm, self.second = name, rng.random() < .35, rng.random() < .5
        base = rng.randrange(400)
        self.fields = []  # (name, type, [closures], number of a buffer or None)
        for i in range(1 if self.arm else rng.randint(2, 5)):
            kind, n = 'call' if self.arm or not i else rng.choice(('call', 'call', 'pair', 'data')), base + 20 * i
            closures = [Owning(rng, f'{name}m{i}{j}', n + 7 * j) for j in range({'call': 1, 'pair': 2, 'data': 0}[kind])]
            self.fields.append((f'f{i}', {'call': 'own fn(i64) -> i64', 'pair': '[2]own fn(i64) -> i64', 'data': 'Buffer(u8)'}[kind], closures, n))
        self.order = rng.sample(self.fields, len(self.fields))
        self.borrowed, self.given = rng.random() < .5, rng.random() < .4

    def made(self, field):
        _, ty, closures, n = field
        calls = [f'try {c.name}(mut space, {c.n}, mut p)' for c in closures]
        return f'try bytes({n}, mut p)' if not calls else calls[0] if len(calls) == 1 else f'{ty} {{ {", ".join(calls)} }}'

    def text(self):
        name, fields = self.name, [f'{f}: {ty}' for f, ty, *_ in self.fields]
        makers = [line for field in self.fields for c in field[2] for line in c.text()]
        body = ['let far = try loud(700, mut p)', 'let near = try bytes(800, mut p)', 'mut heap = system_allocator()', 'mut space = try arena(mut heap, 8192)']
        late = ['let more = [2]Buffer(u8) { try bytes(900, mut p), try bytes(901, mut p) }', 'print("more", more[0][0], more[1][2])']
        if self.arm:
            made = self.made(self.fields[0])
            types = [f'enum H{name} {{ One {{ f: own fn(i64) -> i64, l: Loud }}, Two {{ l: Loud, n: i64, f: own fn(i64) -> i64 }} }}']
            value = f'H{name}.Two {{ l: try loud(600, mut p), n: 1, f: {made} }}' if self.second else f'H{name}.One {{ f: {made}, l: try loud(600, mut p) }}'
            body += [f'let held = {value}', 'match move held {', f'    H{name}.One {{ f, l: _ }}, H{name}.Two {{ l: _, n: _, f }} {{',
                     *indented(indented(['print("arm", f(3))', *late])), '    }', '}']
        else:
            types = [f'type H{name} {{ far: ref Loud, {", ".join(fields)}, near: ref Buffer(u8) }}',
                     f'fn {name}g(v: H{name}) {{ print("given", v.far.id, v.near[0]) }}']
            body.append(f'let held = H{name} {{ near: ref near, {", ".join(f"{field[0]}: {self.made(field)}" for field in self.order)}, far: ref far }}')
            for f, _, closures, _ in self.fields:
                body += [f'let {f}{j} = ref held.{f}{f"[{j}]" if len(closures) > 1 else ""}' for j in range(len(closures))]
                body.append(f'print("{f}", {", ".join(f"{f}{j}({j + 2})" for j in range(len(closures))) or f"held.{f}[1]"})')
            if self.borrowed: body.append('print("lent", apply(fn [ref held](n) { return n + held.far.id as i64 + held.near[2] as i64 }, 4))')
            body += [f'{name}g(move held)' if self.given else 'print("last", held.far.data[1])', *late]
        body.append('print("far", far.id, far.data[0], near[1])')
        return '\n'.join([*types, *makers, f'fn {name}(p: mut i32) -> E!void {{', *indented(body), '}', ''])

    def run(self, points):
        """What the function prints, and the points that are left."""
        world = World(points)

        def make(field):
            if field[2]: world.make([(lambda c=c: c.make(world), lambda c=c: c.end(world)) for c in field[2]])
            else: world.own(field[3])

        def end(field):
            for c in field[2]: c.end(world)
        try:
            with Scope() as scope:
                world.own(700)
                far = scope.add(lambda: world.out.append(f'drop 700 {700 % 251}'))
                world.own(800)
                if self.arm:
                    field = self.fields[0]
                    spare = lambda: world.own(600), lambda: world.out.append(f'drop 600 {600 % 251}')
                    value = lambda: make(field), lambda: end(field)
                    world.make([spare, value] if self.second else [value, spare])
                    spare[1]()
                    held = scope.add(value[1])
                    world.out.append(f'arm {field[2][0].call(3)}')
                else:
                    world.make([(lambda f=f: make(f), lambda f=f: end(f)) for f in self.order])
                    held = scope.add(lambda: [end(f) for f in reversed(self.fields)])
                    for f, _, closures, n in self.fields:
                        world.out.append(' '.join([f, *(str(c.call(j + 2)) for j, c in enumerate(closures))] if closures else [f, str(n % 251)]))
                    if self.borrowed: world.out.append(f'lent {4 + 700 + 800 % 251}')
                    world.out.append(f'given 700 {800 % 251}' if self.given else f'last {700 % 251}')
                scope.drop(held)
                world.own(900)
                world.own(901)
                world.out.append(f'more {900 % 251} {901 % 251}')
                world.out.append(f'far 700 {700 % 251} {800 % 251}')
                scope.drop(far)
        except Failed as error: world.out.append(str(error))
        return world.out, world.points


class Case:
    def __init__(self, seed, index):
        self.rng, self.index, self.names, self.owned = random.Random(f'closures:{seed}'), index, 0, []
        self.holders = []
        lines, steps = [], []
        for _ in range(self.rng.randint(2, 4)):
            text, run = self.statement()
            lines += text
            steps.append(run)
        self.text = '\n'.join([*self.holders, f'fn case_{index}() -> E!void {{', *indented([
            'mut heap = system_allocator()', 'mut space = try arena(mut heap, 8192)', 'mut a: i64 = 1', 'mut b: i64 = 20', 'mut c: i64 = 300',
            'mut p = P { a: 4000, b: 5 }', *lines, 'print(a, b, c, p.a, p.b)']), '}', ''])
        env, self.printed = {'a': 1, 'b': 20, 'c': 300, 'p.a': 4000, 'p.b': 5}, []
        for run in steps: run(env, self.printed)
        self.printed.append(' '.join(str(env[name]) for name in NAMES))

    def statement(self):
        roll = self.rng.random()
        self.names += 1
        name = f'v{self.names}'
        if roll < .2:
            text, make = self.literal(0, NAMES, owned=True)
            self.owned.append(name)
            return [f'let {name} = try closure_in(mut space, {text})'], lambda e, out: e.__setitem__(name, make(e))
        if roll < .3:
            place = self.rng.choice(NAMES)
            return [f'let _{name} = step(mut {place})'], lambda e, out: step(e, place)
        if roll < .5 and self.owned:
            f, n = self.rng.choice(self.owned), self.rng.randrange(50)
            if self.rng.random() < .5: return [f'print({f}({n}))'], lambda e, out: out.append(str(e[f](n)))
            return [f'print(owned({f}, {n}))'], lambda e, out: out.append(str((e[f](n) + e[f](2)) % PRIME))
        if roll < .6:
            (one, first), (two, second) = self.literal(0, NAMES, owned=True), self.literal(0, NAMES, owned=True)
            i, n = self.rng.randrange(2), self.rng.randrange(50)

            def run(e, out):
                f, g = first(e), second(e)
                out.append(str((g if i else f)(n)))
            return [f'let {name}a = try closure_in(mut space, {one})', f'let {name}b = try closure_in(mut space, {two})',
                    f'let {name} = [2]own fn(i64) -> i64 {{ move {name}a, move {name}b }}', f'let {name}r = ref {name}[{i}]', f'print({name}r({n}))'], run
        if roll > .8:
            holder = Holder(self.rng, f'h{self.index}{name}')
            self.holders.append(holder.text())
            points = 10_000 - holder.run(10_000)[1] + 1
            return [f'for i in 1 as i32..{points + 1} {{', '    mut left = i', f'    {holder.name}(mut left) catch |e| {{ failed(e) }}', '}'], \
                lambda e, out: out.extend(line for point in range(1, points + 1) for line in holder.run(point)[0])
        text, value = self.call(2, NAMES)
        return [f'print({text})'], lambda e, out: out.append(str(value(e)))

    def number(self, depth, names):
        """An argument: a number, a variable, a call that changes one, or a call with a closure."""
        roll, n = self.rng.random(), self.rng.randrange(60)
        if roll < .25 or not names: return str(n), lambda e: n
        place = self.rng.choice(names)
        if roll < .5: return place, lambda e: e[place]
        if roll < .85 or not depth: return f'step(mut {place})', lambda e: step(e, place)
        return self.call(depth - 1, names)

    def call(self, depth, names):
        name = self.rng.choice(list(TEMPLATES))
        kinds, run = TEMPLATES[name]
        made = [self.literal(depth, names, typed=name == 'generic') if kind == 'f' else self.number(depth, names) for kind in kinds]
        # The depth of the recursion.
        if name == 'down': made[1] = (f'{(n := self.rng.randrange(9))}', lambda e, n=n: n)
        return f'{name}({", ".join(text for text, _ in made)})', lambda e: run(*[value(e) for _, value in made])

    def literal(self, depth, names, owned=False, typed=False):
        """(text, function that makes the closure when the argument is evaluated)."""
        r = self.rng
        roots = sorted({name.split('.')[0] for name in names})
        captured = [(root, 'copy' if owned else r.choice(('copy', 'copy', 'ref', 'mut'))) for root in r.sample(roots, r.randint(0, min(2, len(roots))))]
        inside = [name for name in names if name.split('.')[0] in dict(captured)]
        changing = [name for name in inside if dict(captured)[name.split('.')[0]] == 'mut']
        lines, steps = [], []
        for place in changing:
            if r.random() < .8:
                k = r.randint(1, 9)
                lines.append(f'{place} = ({place} * 3 + n + {k}) % 9973')
                steps.append(lambda e, n, place=place, k=k: e.__setitem__(place, (e[place] * 3 + n + k) % PRIME))
        if depth and r.random() < .5:
            # The inner closure takes what this one has; it copies, so that it is allowed to be there.
            text, value = self.call(depth - 1, []) if not inside else self.inner(inside)
            lines.append(f'let inner = {text}')
            steps.append(lambda e, n: e.__setitem__('inner', value(e)))
            extra = ' + inner'
        else: extra = ''
        parts, factor = [name for name in inside if r.random() < .8], r.randint(1, 5)
        result = ' + '.join([f'n * {factor}', *parts]) + extra
        head = f'fn [{", ".join(f"{mode} {root}" for root, mode in captured)}]' + ('(n: i64) -> i64' if owned or typed or r.random() < .3 else '(n)')
        text = f'{head} {{ {" ".join([*lines, f"return ({result}) % 9973"])} }}'
        modes = dict(captured)

        def make(e):
            kept = {name: e[name] for name in inside if modes[name.split('.')[0]] != 'mut'}

            def run(n):
                own = Overlay(kept, e)
                for change in steps: change(own, n)
                return (n * factor + sum(own[name] for name in parts) + (own['inner'] if extra else 0)) % PRIME
            return run
        return text, make

    def inner(self, names):
        """A call with a closure that copies one captured variable."""
        place = self.rng.choice(names)
        root, n, k = place.split('.')[0], self.rng.randrange(50), self.rng.randint(1, 9)
        name = self.rng.choice(('apply', 'twice', 'passed', 'hidden'))
        run = TEMPLATES[name][1]

        def value(e):
            kept = e[place]
            return run(lambda m: (kept + m * k) % PRIME, n)
        return f'{name}(fn [copy {root}](m) {{ return ({place} + m * {k}) % 9973 }}, {n})', value


class Overlay:
    """The variables that a closure has of its own, over those that it changes in place."""
    def __init__(self, own, outer): self.own, self.outer = dict(own), outer

    def __getitem__(self, name): return self.own[name] if name in self.own else self.outer[name]

    def __setitem__(self, name, value):
        if name in self.own or name == 'inner': self.own[name] = value
        else: self.outer[name] = value


def program(cases):
    body = [line for case in cases for line in (f'print("case", {case.index})', f'try case_{case.index}()')]
    return '\n'.join([PRELUDE, *(case.text for case in cases), 'fn main() -> E!void {', *indented([*body, 'print(live_allocations())']), '}', ''])


def expected(cases): return ''.join(line + '\n' for case in cases for line in (f'case {case.index}', *case.printed)) + '0\n'


def run(cases, folder):
    from tools.checks.fuzz_differential import execute
    wanted = expected(cases)
    return [f'{name}: {result["status"]}: {first_difference(result["output"].decode(), wanted)}'
            for name, result in execute(program(cases), Path(folder), steps=20_000_000).items()
            if result != {'status': 'exit:0', 'output': wanted.encode()}]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seeds', default='0:60')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--show', action='store_true', help='print the program of the seed and stop')
    parser.add_argument('--folder', help='where the programs are built (default: the folder for temporary files)')
    args = parser.parse_args(argv)
    low, high = (args.seed, args.seed + 1) if args.seed is not None else map(int, args.seeds.split(':'))
    if args.show:
        print(program([Case(low, low)]), end='')
        return 0
    counts, failed, waiting = collections.Counter(), 0, []

    def flush():
        nonlocal failed
        if not waiting: return
        with tempfile.TemporaryDirectory(dir=args.folder) as folder:
            try: found = run(waiting, folder)
            except Exception as error: found = [f'{type(error).__name__}: {getattr(error, "stderr", None) or error}'[:1500]]
        for line in found: print(f'seeds {[case.index for case in waiting]}: {line}', flush=True)
        failed += len(found)
        waiting.clear()
    for seed in range(low, high):
        case = Case(seed, seed)
        with tempfile.TemporaryDirectory(dir=args.folder) as folder: refused = refusal(program([case]), folder)
        counts[refused[0] if refused else 'accepted'] += 1
        if refused is None: waiting.append(case)
        elif refused[0] not in EXPECTED:
            failed += 1
            print(f'seed {seed}: {refused[0]} {refused[1][:300]}', flush=True)
        if len(waiting) == TOGETHER: flush()
    flush()
    print(dict(counts), f'{failed} problems')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
