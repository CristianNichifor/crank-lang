"""Random calls that lend a place as mut and read the same variable in later arguments, against a model.

SPEC.md ("a settled read"): a mut argument is an address until the callee starts, and each later
argument is evaluated, from left to right, into a value of its own. A seed gives one program about a
record with numbers, records, arrays, enums and buffers of them. Each statement calls a function that
first overwrites what it is lent and then prints what it was given. The arguments are places of that
record, literals built from them, results of calls, and calls that change the record or replace its buffers.

The model below runs the same tree with copies. It shares nothing with the compiler.

- a call that leaves the lent address stale and is accepted: a finding (unsound).
- arguments that only read, refused: a finding (SPEC promises them).
- every other refusal is counted by its code.
- an accepted program must print what the model prints: on the interpreter, native with
  AddressSanitizer and UBSan, a native release build, Clang Wasm and Direct Wasm.

    python3 tools/checks/plain_arguments.py --seeds 0:300 --jobs 2
    python3 tools/checks/plain_arguments.py --seed 17
"""
import argparse
import collections
import copy
import random
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.checks.ownership_programs import BACKENDS, attempt, check  # noqa: E402

REFUSED = {'E112', 'E172'}
TYPES = {'N': 'u32', 'P': 'Point', 'A': '[3]u32', 'K': 'Kind', 'I': 'Item'}
FIELDS = {'P': ('x', 'y'), 'I': ('n', 'at', 'kind')}
LISTS = {'items': 'I', 'nums': 'N'}
HEAD = '''import "base:mem"
type Point { x: u32, y: u32 }
enum Kind { None, Number(u32), At(Point), Both { at: Point, all: [3]u32 } }
type Item { n: u32, at: Point, kind: Kind }
type Tree {TEXT n: u32, at: Point, all: [3]u32, kind: Kind, items: Buffer(Item), nums: Buffer(u32) }
fn item(n: u32) -> Item { return Item { n, at: Point { x: n + 1, y: n + 2 }, kind: Kind.At(Point { x: n + 3, y: n + 4 }) } }
fn items(n: u32) -> mem.Error!Buffer(Item) {
    mut heap = system_allocator()
    mut made = try buffer.reserve(Item, mut heap, 3)
    for i in 0..3 { try buffer.push(mut made, item(n + i as u32 * 10)) }
    return move made
}
fn nums(n: u32) -> mem.Error!Buffer(u32) { mut heap = system_allocator() return try buffer.fill(mut heap, 3, n) }
fn showN(v: u32) { print(v) }
fn showP(v: Point) { print(v.x, v.y) }
fn showA(v: [3]u32) { print(v[0], v[1], v[2]) }
fn showK(v: Kind) {
    match v {
        Kind.None { print("none") }
        Kind.Number(n) { print("number", n) }
        Kind.At(at) { print("at", at.x, at.y) }
        Kind.Both { at, all } { print("both", at.x, at.y, all[0], all[1], all[2]) }
    }
}
fn showI(v: Item) { print(v.n, v.at.x, v.at.y) showK(v.kind) }
fn first(t: ref Tree, i: usize) -> Item { return t.items[i] }
fn place(t: ref Tree, i: usize) -> ref Item { return ref t.items[i] }
fn sum(xs: []u32) -> u32 { mut n: u32 = 0 for x in xs { n = (n + x) % 1000 } return n }
fn step(t: mut Tree) -> u32 {
    t.n = (t.n + 1) % 1000
    t.at.x = t.n
    t.all[1] = t.n
    t.kind = Kind.Number(t.n)
    t.items[1].at.y = t.n
    t.nums[1] = t.n
    return t.n
}
fn renew(t: mut Tree) -> Point {
    t.n = (t.n + 1) % 1000
    t.items = items(t.n) catch return t.at
    t.nums = nums(t.n) catch return t.at
    return Point { x: t.n, y: t.at.y }
}
'''


def item(n): return {'n': n, 'at': {'x': n + 1, 'y': n + 2}, 'kind': ('At', {'x': n + 3, 'y': n + 4})}


def start(): return {'n': 5, 'at': {'x': 6, 'y': 7}, 'all': [8, 9, 10], 'kind': ('Number', 11),
                     'items': [item(20 + 10 * i) for i in range(3)], 'nums': [40, 40, 40]}


def step(t):
    t['n'] = n = (t['n'] + 1) % 1000
    t['at']['x'] = t['all'][1] = t['items'][1]['at']['y'] = t['nums'][1] = n
    t['kind'] = 'Number', n
    return n


def renew(t):
    t['n'] = n = (t['n'] + 1) % 1000
    t['items'], t['nums'] = [item(n + 10 * i) for i in range(3)], [n] * 3
    return {'x': n, 'y': t['at']['y']}


def text_of(path):
    """t.items[1].at from ('items', 1, 'at')."""
    return 't' + ''.join(f'[{part}]' if isinstance(part, int) else '.' + part for part in path)


def show(ty, value):
    if ty == 'N': return f'{value}\n'
    if ty == 'P': return f"{value['x']} {value['y']}\n"
    if ty == 'A': return ' '.join(map(str, value)) + '\n'
    if ty == 'I': return f"{value['n']} {value['at']['x']} {value['at']['y']}\n" + show('K', value['kind'])
    tag, held = value
    return {'None': 'none', 'Number': f'number {held}', 'At': f"at {held['x']} {held['y']}" if tag == 'At' else '',
            'Both': f"both {held[0]['x']} {held[0]['y']} {' '.join(map(str, held[1]))}" if tag == 'Both' else ''}[tag] + '\n'


class Program:
    """One seed: its source, the output of the model, and what is true of its calls."""

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.changes = self.rng.random() < 0.4       # calls inside an argument that change the record
        self.state, self.out = start(), ''
        self.functions, self.body = [], []
        self.stale = self.wrote = self.late = False  # an address went stale; an argument wrote; a mut came after a read
        for number in range(self.rng.randint(1, 5)): self.statement(number)
        borrowed = self.rng.random() < 0.3
        head = HEAD.replace('TEXT', ' text: []u8,' if borrowed else '')
        self.source = (head + '\n'.join(self.functions) + '\nfn go(t: mut Tree) -> mem.Error!void {\n    '
                       + '\n    '.join(self.body) + '\n}\nfn main() -> mem.Error!void {\n'
                       + '    let bytes = [2]u8 { 1, 2 }\n    let text = view(bytes)\n' * borrowed
                       + f"    mut t = Tree {{{' text,' * borrowed} n: 5, at: Point {{ x: 6, y: 7 }}, all: [3]u32 {{ 8, 9, 10 }}, "
                         'kind: Kind.Number(11), items: try items(20), nums: try nums(40) }\n    try go(mut t)\n}\n')

    def path(self, ty):
        """A place of this type in the record. The lists always have three elements or more."""
        at = self.rng.randrange(3)
        return self.rng.choice({'N': (('n',), ('at', 'x'), ('all', at), ('nums', at), ('items', at, 'n'), ('items', at, 'at', 'y')),
                                'P': (('at',), ('items', at, 'at')), 'A': (('all',),), 'K': (('kind',), ('items', at, 'kind')),
                                'I': (('items', at),)}[ty])

    def read(self, path):
        value = self.state
        for part in path: value = value[part]
        return copy.deepcopy(value)

    def value(self, ty, depth=2):
        """(text, value) of an argument; its parts run from left to right on the state of the model."""
        r, kind = self.rng, self.rng.random()
        if self.changes and kind < 0.15 and ty in 'NP':
            self.wrote = True
            return ('step(mut t)', step(self.state)) if ty == 'N' else self.renewed()
        if kind < 0.5 or depth == 0:
            path = self.path(ty)
            return text_of(path), self.read(path)
        if kind < 0.6 and ty != 'A':
            at, field = r.randrange(3), {'N': 'n', 'P': 'at', 'K': 'kind', 'I': None}[ty]
            one = self.read(('items', at))
            call = 'place' if ty == 'N' and r.random() < 0.5 else 'first'
            return f'{call}(t, {at})' + (f'.{field}' if field else ''), one[field] if field else one
        if ty == 'N':
            if kind < 0.7: return 'sum(view(t.nums))', sum(self.state['nums']) % 1000
            (a, x), (b, y) = self.value('N', depth - 1), self.value('N', depth - 1)
            return f'({a} + {b}) % 1000', (x + y) % 1000
        if ty == 'A':
            parts = [self.value('N', depth - 1) for _ in range(3)]
            return '[3]u32 { ' + ', '.join(a for a, _ in parts) + ' }', [x for _, x in parts]
        if ty == 'K':
            tag = r.choice(('None', 'Number', 'At', 'Both'))
            if tag == 'None': return 'Kind.None', (tag, None)
            if tag == 'Both':
                (a, x), (b, y) = self.value('P', depth - 1), self.value('A', depth - 1)
                return f'Kind.Both {{ at: {a}, all: {b} }}', (tag, (x, y))
            a, x = self.value('N' if tag == 'Number' else 'P', depth - 1)
            return f'Kind.{tag}({a})', (tag, x)
        names, made = list(FIELDS[ty]), {}
        r.shuffle(names)  # fields run in the order they are written
        written = []
        for name in names:
            a, made[name] = self.value({'at': 'P', 'kind': 'K'}.get(name, 'N'), depth - 1)
            written.append(f'{name}: {a}')
        return f"{TYPES[ty]} {{ {', '.join(written)} }}", made

    def renewed(self):
        self.renewals += 1
        return 'renew(mut t)', renew(self.state)

    def statement(self, number):
        r = self.rng
        self.renewals = 0
        if r.random() < 0.25:
            name = r.choice(tuple(LISTS))
            if r.random() < 0.5:
                a, x = self.value(LISTS[name])
                self.body.append(f'try buffer.push(mut t.{name}, {a})')
                self.state[name].append(x)
                return
            at, writes = r.randrange(3), self.wrote
            a, x = self.value(LISTS[name])
            self.stale |= self.wrote and not writes  # replace has taken its list and place before
            self.body.append(f'let old{number} = buffer.replace(mut t.{name}, {at}, {a}) show{LISTS[name]}(old{number})')
            old, self.state[name][at] = self.state[name][at], x
            self.out += show(LISTS[name], old)
            return
        lent = r.choice(('T', 'N', 'P', 'A', 'K', 'I', 'items', 'nums'))
        path = () if lent == 'T' else (lent,) if lent in LISTS else self.path(lent)
        kinds = [r.choice('NPAKI') for _ in range(r.randint(1, 3))]
        first = r.randrange(len(kinds) + 1) if r.random() < 0.1 else 0
        arguments, values = [], []
        for at, ty in enumerate(kinds):
            if at == first: arguments.append('mut ' + text_of(path))
            if at < first: self.late = True
            before = self.renewals
            a, x = self.value(ty)
            self.stale |= at >= first and self.renewals > before and any(isinstance(part, int) for part in path) and path[0] in LISTS
            arguments.append(a)
            values.append(x)
        if first == len(kinds): arguments.append('mut ' + text_of(path))
        shape = {'T': 'Tree', 'items': 'Buffer(Item)', 'nums': 'Buffer(u32)'}.get(lent) or TYPES[lent]
        parameters = [f'v{i}: {TYPES[ty]}' for i, ty in enumerate(kinds)]
        parameters.insert(first, f'lent: mut {shape}')
        self.functions.append(f"fn f{number}({', '.join(parameters)}) {{\n    {self.overwrite(lent, path)}\n    "
                              + ' '.join(f'show{ty}(v{i})' for i, ty in enumerate(kinds)) + '\n}')
        self.body.append(f"f{number}({', '.join(arguments)})")
        self.out += ''.join(map(show, kinds, values))

    def overwrite(self, lent, path):
        """The first statements of a callee: every place that its arguments came from gets another value."""
        n, t = self.rng.randrange(100, 900), self.state
        new = {'N': (f'{n}', n), 'P': (f'Point {{ x: {n}, y: 1 }}', {'x': n, 'y': 1}), 'A': (f'[3]u32 {{ {n}, 2, 3 }}', [n, 2, 3]),
               'K': (f'Kind.Number({n})', ('Number', n)), 'I': (f'item({n})', item(n))}
        if lent in new:
            place = t
            for part in path[:-1]: place = place[part]
            place[path[-1]] = new[lent][1]
            return f'lent = {new[lent][0]}'
        if lent in LISTS:
            text, value = new[LISTS[lent]]
            t[lent] = [copy.deepcopy(value) for _ in range(3)]
            return (f'for mut one in lent {{ one = {text} }}\n    buffer.truncate(mut lent, 0)\n    '
                    f'for _ in 0..3 {{ buffer.push(mut lent, {text}) catch return }}')
        t.update(n=n, at=new['P'][1], all=new['A'][1], kind=new['K'][1], items=[item(n + 10 * i) for i in range(3)], nums=[n] * 3)
        return (f'for mut one in lent.items {{ one = item(1) }}\n    lent.items = items({n}) catch return\n    lent.nums = nums({n}) catch return\n    '
                + ' '.join(f'lent.{field} = {new[ty][0]}' for field, ty in (('n', 'N'), ('at', 'P'), ('all', 'A'), ('kind', 'K'))))


def examine(seed, backends=tuple(BACKENDS)):
    """(what happened, finding or None) for one seed."""
    program = Program(seed)
    with tempfile.TemporaryDirectory(prefix='plain-') as work:
        code, message, typed = check(program.source, work)
        if code != 'ok':
            if code not in REFUSED: return code, f'unexpected {code}: {message}'
            only_reads = not program.wrote and not program.late
            return 'refused ' + code, f'arguments that only read are refused: {code} {message}' if only_reads else None
        if program.stale: return 'accepted', 'an address went stale and the call is accepted'
        for backend in backends:
            output = attempt(backend, typed, work)
            if output != program.out: return 'accepted', f'{backend} prints {output!r}, the model {program.out!r}'
    return 'accepted, writes inside' if program.wrote else 'accepted, only reads', None


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--seeds', default='0:200', help='START:STOP')
    parser.add_argument('--seed', type=int, help='print one program, the model and the finding')
    parser.add_argument('--jobs', type=int, default=1)
    options = parser.parse_args()
    if options.seed is not None:
        program = Program(options.seed)
        print(program.source, program.out, *examine(options.seed), sep='\n')
        return 0
    seeds = range(*map(int, options.seeds.split(':')))
    counts, findings = collections.Counter(), 0
    with ProcessPoolExecutor(options.jobs) as pool:
        for seed, (what, finding) in zip(seeds, pool.map(examine, seeds, chunksize=4)):
            counts[what] += 1
            if finding:
                findings += 1
                print(f'seed {seed}: {finding[:600]}', flush=True)
    print(dict(sorted(counts.items())), f'findings {findings}')
    return bool(findings)


if __name__ == '__main__': sys.exit(main())
