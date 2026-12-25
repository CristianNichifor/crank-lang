#!/usr/bin/env python3
"""Random programs that pass, forward and store closures, compared with a Python model.

    python3 tools/checks/closure_programs.py --seeds 0:300
    python3 tools/checks/closure_programs.py --seed 7 --show

A closure captures numbers and a record by copy, ref or mut and goes to functions that call
it, forward it, call it for a loop or are recursive or generic; some have locals and functions
with the names that the compiler gives to captures and copies. Arguments change the captured
variables before and after the literal. Closures of an arena are called later, also through a
function and from an array. A case that the checker refuses is counted by its code.
"""
import argparse
import collections
from pathlib import Path
import random
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks.task_sharing import first_difference, indented, refusal  # noqa: E402

TOGETHER = 4  # accepted cases built as one program: a debug Clang Wasm frame grows with the closures of the whole program
PRIME = 9973
EXPECTED = {'E112', 'E172'}  # the closure and another argument reach one variable
PRELUDE = '''import "base:mem"
error E { include mem.Error, include mem.ArenaError }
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


class Case:
    def __init__(self, seed, index):
        self.rng, self.index, self.names, self.owned = random.Random(f'closures:{seed}'), index, 0, []
        lines, steps = [], []
        for _ in range(self.rng.randint(2, 4)):
            text, run = self.statement()
            lines += text
            steps.append(run)
        self.text = '\n'.join([f'fn case_{index}() -> E!void {{', *indented([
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
