"""Random programs that keep views of some fields of a record while others are written, against a model.

SPEC.md ("Mutable parameter exclusivity"): a slice or a ref made from a field of a record holds that field and
not the record, also through calls whose result comes from it. A seed gives one program over a record with owners,
an array, a nested record, elements and a view field. Its calls write one place and then read a view that they get.

The model runs the same statements on objects and shares nothing with the compiler. A view refers to its
storage and to the state the storage had when the view was made.

- a view read after its storage was written or freed, in an accepted program: a finding (unsound).
- a refusal of a program whose views and writes never use the same field of the record: a finding.
- every other refusal is counted by its code.
- an accepted program must print what the model prints: on the interpreter, native with
  AddressSanitizer and UBSan, a native release build, Clang Wasm and Direct Wasm.

    python3 tools/checks/field_views.py --seeds 0:300 --jobs 2
    python3 tools/checks/field_views.py --seed 17
"""
import argparse
import collections
import random
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.checks.ownership_programs import BACKENDS, attempt, check  # noqa: E402

REFUSED = {'E112', 'E172', 'E715'}
HEAD = '''import "base:mem"
type Item { name: [3]u8, tag: [2]u8 }
type Inner { leaf: Buffer(u8), last: Buffer(u8) }
type Rec { last: Buffer(u8), leaf: Buffer(u8), arr: [4]u8, inner: Inner, rows: Buffer(Item), text: []u8, n: usize }
fn new(text: []u8) -> mem.Error!Rec {
    mut heap = system_allocator()
    let inner = Inner { leaf: try buffer.fill(mut heap, 2, 5 as u8), last: try buffer.fill(mut heap, 3, 6 as u8) }
    let one = Item { name: [3]u8 { 1, 2, 3 }, tag: [2]u8 { 4, 5 } }
    return Rec { last: try buffer.fill(mut heap, 1, 7 as u8), leaf: try buffer.fill(mut heap, 4, 8 as u8), arr: [4]u8 { 1, 2, 3, 4 },
        inner: move inner, rows: try buffer.fill(mut heap, 2, one), text, n: 0 }
}
fn sum(v: []u8) -> u8 {
    mut s: u32 = 0
    for x in v { s = (s * 3 + x as u32) % 50 }
    return s as u8
}
fn show(v: []u8) { print(v.len, sum(v)) }
fn part(v: []u8, from: usize) -> []u8 { if from < v.len { return v[from..] } return v }
fn first(a: []u8, b: []u8) -> []u8 { return a }
fn either(a: []u8, b: []u8) -> []u8 { if a.len > b.len { return a } return b }
fn swap(a: []u8, b: []u8, n: usize) -> []u8 { if n == 0 { return a } return swap(b, a, n - 1) }
fn same(comptime T: Type, v: []T) -> []T { return v }
fn tried(v: []u8) -> mem.Error![]u8 { return v }
fn held(b: ref Buffer(u8)) -> []u8 { return view(b) }
fn inside(i: ref Inner) -> []u8 { return view(i.leaf) }
fn item(rows: ref Buffer(Item), at: usize) -> ref Item { return ref rows[at] }
fn whole(r: ref Rec) -> []u8 { return view(r.last) }
fn grow(b: mut Buffer(u8)) -> usize {
    let n = b.len % 5 + 1
    buffer.truncate(mut b, 0)
    for _ in 0..n { buffer.push(mut b, 9) catch return 0 }
    return 1
}
fn poke(a: mut []u8) -> usize { a[0] = (a[0] + 1) % 50 return 1 }
fn fill(b: mut Buffer(u8), v: []u8) { let _n = grow(mut b) b[0] = sum(v) }
fn give(v: []u8, b: mut Buffer(u8)) { let _n = grow(mut b) b[0] = sum(v) }
fn mark(a: mut []u8, v: []u8) { let _n = poke(mut a) a[0] = sum(v) }
fn all(r: mut Rec) { r.n += 1 let _n = grow(mut r.last) let _m = poke(mut r.arr) }
'''
OWNERS = {'last': 'last', 'leaf': 'leaf', 'inner.leaf': 'inner', 'inner.last': 'inner'}
ARRAYS = {'arr': 'arr', 'rows[0].name': 'rows', 'rows[1].tag': 'rows'}
GROUPS = ('last', 'leaf', 'arr', 'inner', 'rows')


class Storage:
    def __init__(self, data): self.data, self.state = list(data), 0


class View:
    def __init__(self, storage, start=0): self.storage, self.start, self.state = storage, start, storage.state

    def read(self, run):
        if self.storage.state != self.state: run.stale = True
        return self.storage.data[self.start:]


class Run:
    """The model: a statement list over views (names) and the places of the record."""

    def __init__(self):
        self.out, self.stale, self.n = [], False, 0
        self.env = {'d': View(Storage([4, 5, 6]))}
        self.places = {'last': Storage([7]), 'leaf': Storage([8] * 4), 'arr': Storage([1, 2, 3, 4]), 'inner.leaf': Storage([5, 5]), 'inner.last': Storage([6] * 3)}
        for at in (0, 1): self.places |= {f'rows[{at}].name': Storage([1, 2, 3]), f'rows[{at}].tag': Storage([4, 5])}

    def sum(self, view):
        found = 0
        for x in view.read(self): found = (found * 3 + x) % 50
        return found

    def write(self, place, view=None):
        """What grow or poke does to a place, and then the number that a view read afterwards gives."""
        storage = self.places[place]
        storage.data = [9] * (len(storage.data) % 5 + 1) if place in OWNERS else [(storage.data[0] + 1) % 50, *storage.data[1:]]
        storage.state += 1
        if view is not None: storage.data[0] = self.sum(view)

    def view(self, e):
        kind, *rest = e
        if kind == 'var': return self.env[rest[0]]
        if kind == 'text': return self.env['d']
        if kind in {'place', 'held', 'alias'}: return View(self.places[rest[0]])
        if kind == 'inside': return View(self.places['inner.leaf'])
        if kind == 'whole': return View(self.places['last'])
        if kind == 'item': return View(self.places['rows[1].name'])
        base = self.view(rest[0])
        if kind in {'same', 'tried'}: return base
        if kind in {'part', 'after'}:
            if kind == 'after': self.write(rest[1])  # the view exists before the other argument runs
            if len(base.read(self)) < 2: return base
            made = View(base.storage, base.start + 1)
            made.state = base.state
            return made
        other = self.view(rest[1])
        if kind == 'first': return base
        if kind == 'swap': return other
        return base if len(base.read(self)) > len(other.read(self)) else other

    def run(self, body):
        for kind, *a in body:
            if kind == 'view': self.env[a[0]] = self.view(a[1])
            elif kind in {'lend', 'give'}: self.write(a[0], self.view(a[1]))
            elif kind == 'write': self.write(a[0])
            elif kind == 'count': self.n += 1
            elif kind == 'all': self.n += 1; self.write('last'); self.write('arr')
            elif kind == 'show': v = self.view(a[0]); self.out.append(f'{len(v.read(self))} {self.sum(v)}')
            elif kind == 'twice':
                for _ in range(2): self.run(a[0])
            elif kind == 'each':
                seen = self.view(a[0])
                for x in seen.read(self): self.out.append(str(x)); self.run(a[1]); seen.read(self)
            elif kind == 'rows':
                for at in (0, 1):
                    self.places |= {'e.name': self.places[f'rows[{at}].name'], 'e.tag': self.places[f'rows[{at}].tag']}
                    self.run(a[0])
            elif kind == 'if': self.run(a[0] if self.n % 2 else a[1])


class Program:
    def __init__(self, seed):
        self.random, self.count = random.Random(seed), 0
        # The views show some fields and the writes go to others: all such programs are right. In 6 of 10
        # programs one or two places are taken from the other side, which is wrong only if a view is read later.
        self.slips = 0 if self.random.random() < 0.4 else self.random.randint(1, 2)
        self.apart = not self.slips
        self.local = self.random.random() < 0.4
        shown = set(self.random.sample(GROUPS, self.random.randint(1, 4)))
        places = {**OWNERS, **ARRAYS}
        self.shown = [place for place in places if places[place] in shown]
        self.written = [place for place in places if places[place] not in shown]
        # A local record over d lends d with each of its fields: such a program shows d only through the record.
        # Half of the records have no view field; for mut over a field keeps the others free only there.
        self.plain = self.random.random() < 0.5
        self.given = [] if self.local and not self.plain else ['d']
        self.body = [('view', self.name(), self.view(self.given))]
        names = [*self.given, self.body[0][1]]
        self.body += [self.statement(names, 0) for _ in range(self.random.randint(4, 9))]
        self.body += [('show', ('var', name)) for name in names[-2:]]
        run = Run()
        run.run(self.body)
        for place in ('last', 'leaf', 'arr', 'inner.leaf', 'inner.last', 'rows[0].name', 'rows[1].tag'):
            run.env['z'] = View(run.places[place])
            run.run([('show', ('var', 'z'))])
        self.stale, self.output = run.stale, '\n'.join(run.out) + '\n'
        ends = [f'    show({self.words(("place", place))})' for place in ('last', 'leaf', 'arr', 'inner.leaf', 'inner.last', 'rows[0].name', 'rows[1].tag')]
        call = ['    try work(view(data))'] if self.local else ['    let more = [3]u8 { 4, 5, 6 }', '    mut c = try new(view(more))', '    try work(mut c, view(data))']
        lines = ['fn work(d: []u8) -> mem.Error!void {' if self.local else 'fn work(c: mut Rec, d: []u8) -> mem.Error!void {',
                 *['    mut c = try new(d)'] * self.local, *self.text(self.body, 1), *ends, '}',
                 'fn main() -> mem.Error!void {', '    let data = [3]u8 { 4, 5, 6 }', *call, '}']
        head = HEAD.replace('text: []u8, n: usize', 'n: usize').replace(', text, n: 0', ', n: 0') if self.plain else HEAD
        self.source = head + '\n'.join(lines) + '\n'

    def slip(self, chance=0.2):
        """Whether to take a place from the other side now."""
        if not self.slips or self.random.random() > chance: return False
        self.slips -= 1
        return True

    def owned(self, places): return [place for place in places if place in OWNERS]

    def name(self):
        self.count += 1
        return f'v{self.count}'

    def view(self, names, depth=0, element=False, bound=False):
        pick = self.random.choice
        kinds = ['var', 'var'] * bool(names) + ['text', 'place', 'place', 'place']
        if self.owned(self.shown): kinds += ['held', 'alias']
        if 'inner.leaf' in self.shown: kinds.append('inside')
        if 'rows[0].name' in self.shown: kinds.append('item')
        if depth < 2: kinds += ['part', 'part', 'either', 'swap', 'same', 'tried', 'first']
        kind = pick(kinds)
        if self.slip(0.1): return pick([('whole',), ('place', pick(self.written)), ('place', pick(self.written)), ('after', self.view(names, 2, element), pick(self.written + self.shown))])
        more = lambda: self.view(names, depth + 1, element, bound)
        if kind == 'var': return kind, pick(names)
        if kind == 'place': return kind, pick(self.shown + ['e.name', 'e.tag'] * element)
        if kind in {'held', 'alias'}: return kind, pick(self.owned(self.shown))
        if kind in {'part', 'same', 'tried'}: return kind, more()
        if kind == 'after': return kind, more(), pick(self.written)
        # What a call never returns ends with the call, so a binding may read a written field for it.
        if kind == 'first': return kind, more(), ('place', pick(self.written)) if bound and depth == 0 and self.written else more()
        return (kind, more(), more()) if kind in {'either', 'swap'} else (kind,)

    def statement(self, names, depth, element=False):
        pick = self.random.choice
        kinds = ['view', 'view', 'show', 'count'] + (['twice', 'if'] + ['each'] * (not self.apart or not self.local or self.plain) + ['rows'] * (self.plain and not self.apart and not element) if depth < 2 else [])
        if self.written: kinds += ['lend'] * 4 + ['give'] * 2 + ['write'] * 3
        kind = 'all' if self.slip(0.02) else pick(kinds)
        written = (self.shown if kind in {'lend', 'give', 'write'} and self.slip() else self.written) + ['e.name', 'e.tag'] * element
        body = lambda element=element: self.block(names, depth, element)
        if kind == 'view':
            # What may come from two places, one of them written later, is where a rule goes wrong most easily.
            other = [('place', pick(self.written)), ('whole',)] if self.written else [('whole',)]
            shown = self.view(names, 1, element)
            made = kind, self.name(), (pick(('either', 'swap')), *self.random.sample([shown, pick(other)], 2)) if self.slip() else self.view(names, 0, element, True)
            names.append(made[1])
            return made
        if kind == 'show': return kind, self.view(names, 0, element)
        if kind == 'write': return kind, pick(written)
        if kind == 'lend': return kind, pick(written), self.view(names, 0, element)
        if kind == 'give': return (kind, pick(self.owned(written)), self.view(names, 0, element)) if self.owned(written) else ('count',)
        if kind == 'each': return kind, self.view(names, 0, element), body()
        if kind == 'if': return kind, body(), body()
        if kind in {'twice', 'rows'}: return kind, body(element or kind == 'rows')
        return (kind,)

    def block(self, names, depth, element):
        inner = list(names)
        return [self.statement(inner, depth + 1, element) for _ in range(self.random.randint(1, 3))]

    @staticmethod
    def place(place): return place if place.startswith('e.') else 'c.' + place

    def words(self, e):
        kind, *rest = e
        if kind == 'var': return rest[0]
        if kind == 'text': return 'd' if self.plain else 'c.text'
        if kind == 'inside': return 'inside(c.inner)'
        if kind == 'whole': return 'whole(c)'
        if kind == 'item': return 'item(c.rows, 1).name[0..3]'
        if kind == 'place': return f'view({self.place(rest[0])})' if rest[0] in OWNERS else f'{self.place(rest[0])}[0..{4 if rest[0] == "arr" else 2 if "tag" in rest[0] else 3}]'
        if kind == 'held': return f'held({self.place(rest[0])})'
        if kind == 'alias': return f'{self.place(rest[0])}[0..{self.place(rest[0])}.len]'
        if kind == 'part': return f'part({self.words(rest[0])}, 1)'
        if kind == 'after': return f'part({self.words(rest[0])}, {self.change(rest[1])})'
        if kind == 'tried': return f'try tried({self.words(rest[0])})'
        if kind == 'same': return f'same({self.words(rest[0])})'
        return f'{kind}({self.words(rest[0])}, {self.words(rest[1])}{", 1" * (kind == "swap")})'

    def change(self, place): return f'grow(mut {self.place(place)})' if place in OWNERS else f'poke(mut {self.place(place)})'

    def text(self, body, depth):
        pad, lines = '    ' * depth, []
        for kind, *a in body:
            if kind == 'view': lines.append(f'{pad}let {a[0]} = {self.words(a[1])}')
            elif kind == 'lend': lines.append(pad + (f'fill(mut {self.place(a[0])}, ' if a[0] in OWNERS else f'mark(mut {self.place(a[0])}, ') + self.words(a[1]) + ')')
            elif kind == 'give': lines.append(f'{pad}give({self.words(a[1])}, mut {self.place(a[0])})')
            elif kind == 'write':
                self.count += 1
                lines.append(f'{pad}let _{self.count} = {self.change(a[0])}')
            elif kind == 'count': lines.append(f'{pad}c.n += 1')
            elif kind == 'all': lines.append(f'{pad}all(mut c)')
            elif kind == 'show': lines.append(f'{pad}show({self.words(a[0])})')
            elif kind == 'twice': lines += [f'{pad}for _ in 0..2 {{', *self.text(a[0], depth + 1), pad + '}']
            elif kind == 'rows': lines += [f'{pad}for mut e in c.rows {{', *self.text(a[0], depth + 1), pad + '}']
            elif kind == 'each':
                self.count += 1
                lines += [f'{pad}for x{self.count} in {self.words(a[0])} {{', f'{pad}    print(x{self.count})', *self.text(a[1], depth + 1), pad + '}']
            else: lines += [f'{pad}if c.n % 2 == 1 {{', *self.text(a[0], depth + 1), pad + '} else {', *self.text(a[1], depth + 1), pad + '}']
        return lines


def examine(seed, backends=tuple(BACKENDS)):
    """(what happened, the finding or None) for one seed."""
    program = Program(seed)
    with tempfile.TemporaryDirectory() as work:
        code, message, typed = check(program.source, work)
        if typed is None:
            if code not in REFUSED: return 'refused', f'unexpected refusal: {code} {message}'
            return 'refused ' + code, f'a program that writes no field it shows is refused: {code} {message}' if program.apart else None
        if program.stale: return 'accepted', 'a view is read after its storage was written: accepted'
        for backend in backends:
            found = attempt(backend, typed, work)
            if found != program.output: return 'accepted', f'{backend} prints {found!r}, the model {program.output!r}'
    return 'accepted, fields apart' if program.apart else 'accepted, any fields', None


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--seeds', default='0:200', help='START:STOP')
    parser.add_argument('--seed', type=int, help='print one program, what the model prints and the finding')
    parser.add_argument('--jobs', type=int, default=1)
    given = parser.parse_args()
    if given.seed is not None:
        program = Program(given.seed)
        print(program.source, '\nmodel:', 'stale' if program.stale else repr(program.output), examine(given.seed))
        return 0
    start, stop = map(int, given.seeds.split(':'))
    counts, findings = collections.Counter(), 0
    with ProcessPoolExecutor(given.jobs) as pool:
        for seed, (what, finding) in zip(range(start, stop), pool.map(examine, range(start, stop), chunksize=4)):
            counts[what] += 1
            if finding:
                findings += 1
                print(f'seed {seed}: {finding[:600]}', flush=True)
    print(dict(sorted(counts.items())), 'findings', findings)
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
