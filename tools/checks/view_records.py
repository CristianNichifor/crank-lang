"""Random programs that lend records with read-only views while other views are live, against a model.

SPEC.md ("Mutable parameter exclusivity", docs/reference/stored-views.md): lending such a record as mut
writes the record and its own storage, never the bytes its views show. A seed gives one program with two
arrays, a slice parameter, records over them with an array and a buffer of their own, and views and copies
taken from all of these. The statements lend, change and replace the records, write the arrays and read views.
Half of the programs that write storage also have a record that writes one array, and shows and refers to another.
It is set again with the arrays swapped or not, and written while views, mut views that move on, and refs from
before and after that are live.

The model below runs the same statements on objects. It shares nothing with the compiler. A view refers to
its storage and to the state the storage had when the view was made.

- a view read after its storage was written, moved or freed, in an accepted program: a finding (unsound).
- a refusal of a program that writes only records, and takes no view of their own storage: a finding.
- every other refusal is counted by its code.
- an accepted program must print what the model prints: on the interpreter, native with
  AddressSanitizer and UBSan, a native release build, Clang Wasm and Direct Wasm.

    python3 tools/checks/view_records.py --seeds 0:300 --jobs 2
    python3 tools/checks/view_records.py --seed 17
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
type Cur { text: []u8, at: usize }
type Rec { text: []u8, at: usize, cur: Cur, own: [3]u8, buf: Buffer(u8) }
fn new(text: []u8, cur: Cur) -> mem.Error!Rec {
    mut heap = system_allocator()
    return Rec { text, at: 0, cur, own: [3]u8 { 1, 2, 3 }, buf: try buffer.fill(mut heap, 2, 7 as u8) }
}
fn show(v: []u8) {
    mut n: u32 = 0
    for x in v { n = n * 3 + x as u32 }
    print(v.len, n)
}
fn part(v: []u8) -> []u8 { if v.len > 1 { return v[1..] } return v }
fn either(a: []u8, b: []u8) -> []u8 { if a.len > b.len { return a } return b }
fn stored(r: ref Rec) -> []u8 { return view(r.buf) }
fn bump(r: mut Rec) { r.at += 1 r.cur.at += 2 }
fn store(r: mut Rec) { r.own[0] = (r.own[0] + 1) % 50 }
fn push(r: mut Rec) { mut heap = system_allocator() r.buf = buffer.fill(mut heap, r.buf.len % 4 + 1, 9 as u8) catch return }
fn clear(r: mut Rec) { r.cur = Cur { text: "xy", at: 5 } r.at = 0 }
fn renew(r: mut Rec) {
    mut heap = system_allocator()
    let buf = buffer.fill(mut heap, 2, 7 as u8) catch return
    r.at = 0
    r.cur = Cur { text: "k", at: 1 }
    r.own = [3]u8 { 1, 2, 3 }
    r.buf = move buf
}
fn turn(c: mut Cur) { c = Cur { text: "turn", at: c.at + 1 } }
fn poke(a: mut []u8) { a[0] = (a[0] + 1) % 50 }
type Out { out: mut []u8, text: []u8, one: ref u8 }
fn mark(a: mut []u8, v: []u8) { a[0] = (a[0] + 1) % 50 show(v) }
'''
CHANGES = ('bump', 'store', 'push', 'clear', 'renew')


class Storage:
    def __init__(self, data): self.data, self.state = list(data), 0

    def write(self, data): self.data, self.state = list(data), self.state + 1


class View:
    def __init__(self, storage, start=0): self.storage, self.start, self.state = storage, start, storage.state

    def read(self, run):
        if self.storage.state != self.state: run.stale = True
        return self.storage.data[self.start:]


def static(text): return View(Storage(text.encode()))


class Rec:
    def __init__(self, text, cur): self.text, self.at, self.cur, self.own, self.buf = text, 0, cur, Storage([1, 2, 3]), Storage([7, 7])


class Run:
    """The model: a statement list over an environment of views, copies ([view, at]) and records."""

    def __init__(self): self.out, self.stale, self.env = [], False, {}

    def show(self, view):
        found, n = view.read(self), 0
        for x in found: n = n * 3 + x
        self.out.append(f'{len(found)} {n}')

    def change(self, name, r):
        if name == 'bump': r.at += 1; r.cur[1] += 2
        elif name == 'store': r.own.write([(r.own.data[0] + 1) % 50, *r.own.data[1:]])
        elif name == 'push': r.buf.write([9] * (len(r.buf.data) % 4 + 1))
        elif name == 'clear': r.cur, r.at = [static('xy'), 5], 0
        else:
            r.own.write(()); r.buf.write(())  # the old ones are gone
            r.at, r.cur, r.own, r.buf = 0, [static('k'), 1], Storage([1, 2, 3]), Storage([7, 7])

    def view(self, e):
        kind, *rest = e
        if kind == 'var': return self.env[rest[0]]
        if kind == 'array': return View(self.env[rest[0]])
        if kind == 'part':
            base = self.view(rest[0])
            return self.at(base, base.start + 1) if len(base.read(self)) > 1 else base
        if kind == 'either':
            a, b = self.view(rest[0]), self.view(rest[1])
            return a if len(a.read(self)) > len(b.read(self)) else b
        r = self.env[rest[0]]
        if kind == 'copied': return r[0]
        if kind == 'outtext': return r[1]
        return r.text if kind == 'text' else r.cur[0] if kind == 'curtext' else View(r.own if kind == 'own' else r.buf)

    @staticmethod
    def turn(held):
        c = held if isinstance(held, list) else held.cur
        c[:] = [static('turn'), c[1] + 1]

    @staticmethod
    def at(base, start):
        made = View(base.storage, start)
        made.state = base.state
        return made

    def cur(self, e):
        kind, *rest = e
        if kind == 'copy': return list(self.env[rest[0]])
        return list(self.env[rest[0]].cur) if kind == 'cur' else [self.view(rest[0]), 3]

    @staticmethod
    def poke(s): s.write([(s.data[0] + 1) % 50, *s.data[1:]])

    def run(self, body):
        exits = []
        for kind, *a in body:
            if kind in {'view', 'moving', 'again'}: self.env[a[0]] = self.view(a[1])
            elif kind == 'copy': self.env[a[0]] = self.cur(a[1])
            elif kind == 'rec': self.env[a[0]] = Rec(self.view(a[1]), self.cur(a[2]))
            elif kind == 'change': self.change(a[0], self.env[a[1]])
            elif kind == 'turn': self.turn(self.env[a[0]])
            elif kind == 'field': self.env[a[0]].at += 1
            elif kind == 'poke': self.poke(self.env[a[0]])
            elif kind == 'set': self.env['w'] = self.env[a[0]], View(self.env[a[1]]), View(self.env[a[1]], 1)
            elif kind == 'ref': self.env[a[0]] = self.env['w'][2]
            elif kind == 'showref': self.out.append(str(self.env[a[0]].read(self)[0]))
            elif kind == 'mark': self.poke(self.env['w'][0])
            if kind in {'show', 'mark'} and a[0]: self.show(self.view(a[0]))
            if kind == 'numbers': r = self.env[a[0]]; self.out.append(f'{r.at} {r.cur[1]} {r.own.data[0]} {len(r.buf.data)}')
            elif kind == 'number': self.out.append(str(self.env[a[0]][1]))
            elif kind == 'defer': exits.append(a)
            elif kind == 'twice':
                for _ in range(2): self.run(a[0])
            elif kind == 'each':
                seen = self.view(a[0])
                for x in seen.read(self): self.out.append(str(x)); self.run(a[1]); seen.read(self)
            elif kind == 'if': self.run(a[1] if self.env[a[0]].at % 2 else a[2])
        for name, record in reversed(exits): self.change(name, self.env[record])


class Program:
    def __init__(self, seed):
        self.random, self.count, self.made = random.Random(seed), 0, False
        # A third of the programs writes only records and looks at no storage inside them: all are right.
        self.quiet = self.random.random() < 0.35
        self.outs = not self.quiet and self.random.random() < 0.5
        names = {'v': ['d'], 'c': [], 'r': [], 'm': [], 'n': []}
        self.body = [('set', 'b0', 'b1')] * self.outs + [self.statement(names, 0, kind) for kind in ('rec', 'view')]
        self.body += [self.statement(names, 0) for _ in range(self.random.randint(5, 11))]
        for name in names['n'][-1:]: self.body.append(('showref', name))
        for name in dict.fromkeys(names['m'][-1:] + names['v'][-2:]): self.body.append(('show', ('var', name)))
        self.reads_only = self.quiet
        run = Run()
        run.env = {'d': View(Storage([4, 5, 6])), 'a0': Storage([1, 2, 3, 4]), 'a1': Storage([8, 9]), 'b0': Storage([11, 12]), 'b1': Storage([21, 22, 23])}
        run.run(self.body)
        self.stale, self.output = run.stale, '\n'.join(run.out) + '\n'
        lines = ['fn work(d: []u8) -> mem.Error!void {', '    mut a0 = [4]u8 { 1, 2, 3, 4 }', '    mut a1 = [2]u8 { 8, 9 }',
                 *['    mut b0 = [2]u8 { 11, 12 }', '    mut b1 = [3]u8 { 21, 22, 23 }'] * self.outs,
                 *self.text(self.body, 1), '}', 'fn main() -> mem.Error!void {', '    let data = [3]u8 { 4, 5, 6 }', '    try work(view(data))', '}']
        self.source = HEAD + '\n'.join(lines) + '\n'

    def name(self, letter):
        self.count += 1
        return f'{letter}{self.count + 1}'

    def view(self, names, depth=0):
        pick = self.random.choice
        kinds = ['var', 'var', 'array']
        if names['r']: kinds += ['text', 'text', 'curtext', 'curtext'] + ([] if self.quiet else ['own', 'buf', 'stored'])
        if names['c']: kinds.append('copied')
        if self.outs: kinds = ['outtext', 'outtext', 'outtext', 'var'] + ['part'] * (depth < 1)
        if depth < 1: kinds += ['part', 'part', 'either']
        kind = pick(kinds)
        if kind == 'var': return kind, pick(names['v'])
        if kind == 'array': return kind, pick(('a0', 'a1'))
        if kind == 'outtext': return kind, 'w'
        if kind == 'part': return kind, self.view(names, 1)
        if kind == 'either': return kind, self.view(names, 1), self.view(names, 1)
        return kind, pick(names['c' if kind == 'copied' else 'r'])

    def cur(self, names):
        kinds = ['new'] + ['cur'] * bool(names['r']) + ['copy'] * bool(names['c'])
        kind = self.random.choice(kinds)
        return (kind, ('var', self.random.choice(names['v']))) if kind == 'new' else (kind, self.random.choice(names['c' if kind == 'copy' else 'r']))

    def statement(self, names, depth, kind=None):
        pick = self.random.choice
        if kind is None:
            kinds = ['view', 'view', 'copy', 'change', 'change', 'change', 'change', 'turn', 'field', 'show', 'show', 'showc', 'numbers']
            kinds += ['rec'] * (depth == 0) + ([] if self.quiet else ['poke'])
            if self.outs: kinds = ['view', 'moving', 'moving', 'ref', 'ref', 'showref', 'again', 'set', 'set', 'mark', 'mark', 'mark', 'show', 'show', 'copy', 'turn']
            kind = pick(kinds + (['twice', 'each', 'if', 'defer'] if depth < 2 else []))
        if kind == 'showc' and not names['c']: kind = 'show'
        inner = {key: list(held) for key, held in names.items()}
        body = lambda: [self.statement(inner, depth + 1) for _ in range(self.random.randint(1, 3))]
        if kind == 'rec':
            made = (kind, self.name('r'), ('var', pick(names['v'])), self.cur(names))
            names['r'].append(made[1])
            return made
        if kind == 'again' and not names['m'] or kind == 'showref' and not names['n']: kind = 'view'
        if kind == 'again': return kind, pick(names['m']), self.view(names)
        if kind == 'showref': return kind, pick(names['n'])
        if kind == 'ref':
            names['n'].append(self.name('n'))
            return kind, names['n'][-1]
        if kind in {'view', 'moving'}:
            made = kind, self.name('v'), self.view(names)
            names['v'].append(made[1])
            if kind == 'moving': names['m'].append(made[1])
            return made
        if kind == 'copy':
            made = kind, self.name('c'), self.cur(names)
            names['c'].append(made[1])
            return made
        if kind in {'change', 'defer'}: return kind, pick(CHANGES), pick(names['r'])
        if kind == 'turn': return kind, pick(names['r'] + names['c'])
        if kind in {'field', 'numbers'}: return kind, pick(names['r'])
        if kind == 'poke': return kind, pick(('a0', 'a1'))
        if kind == 'set': return kind, *pick((('b0', 'b1'), ('b1', 'b0')))
        if kind == 'mark': return kind, pick((None, self.view(names)))
        if kind == 'showc': return 'number', pick(names['c'])
        if kind == 'show': return kind, self.view(names)
        if kind == 'twice': return kind, body()
        # A loop over a view inside a record keeps the record as it is, also where only its views would change.
        if kind == 'each': return kind, ('var', pick(names['v'])) if self.quiet or self.random.random() < 0.4 else self.view(names, 1), body()
        then = body()
        inner = {key: list(held) for key, held in names.items()}
        return 'if', pick(names['r']), then, body()

    def words(self, e):
        kind, *rest = e
        if kind == 'var': return rest[0]
        if kind == 'array': return f'{rest[0]}[0..]'
        if kind in {'part', 'either'}: return f'{kind}({", ".join(map(self.words, rest))})'
        return {'text': '{}.text', 'outtext': '{}.text', 'copied': '{}.text', 'curtext': '{}.cur.text', 'own': '{}.own[0..]', 'buf': 'view({}.buf)', 'stored': 'stored({})'}[kind].format(rest[0])

    def cur_words(self, e):
        return e[1] if e[0] == 'copy' else f'{e[1]}.cur' if e[0] == 'cur' else f'Cur {{ text: {self.words(e[1])}, at: 3 }}'

    def text(self, body, depth):
        pad, lines = '    ' * depth, []
        for kind, *a in body:
            if kind in {'view', 'moving', 'again'}: lines.append(f'{pad}{dict(view="let ", moving="mut ", again="")[kind]}{a[0]} = {self.words(a[1])}')
            elif kind == 'ref': lines.append(f'{pad}let {a[0]} = ref w.one')
            elif kind == 'showref': lines.append(f'{pad}print({a[0]} + 0)')
            elif kind == 'copy': lines.append(f'{pad}mut {a[0]} = {self.cur_words(a[1])}')
            elif kind == 'rec':
                lines += [f'{pad}let {a[0]}c = {self.cur_words(a[2])}', f'{pad}mut {a[0]} = try new({self.words(a[1])}, {a[0]}c)']
            elif kind == 'change': lines.append(f'{pad}{a[0]}(mut {a[1]})')
            elif kind == 'defer': lines.append(f'{pad}defer {a[0]}(mut {a[1]})')
            elif kind == 'turn': lines.append(f'{pad}turn(mut {a[0]}{".cur" * (a[0][0] == "r")})')
            elif kind == 'field': lines.append(f'{pad}{a[0]}.at += 1')
            elif kind == 'poke': lines.append(f'{pad}poke(mut {a[0]}[0..])')
            elif kind == 'set':
                lines.append(f'{pad}{"" if self.made else "mut "}w = Out {{ out: {a[0]}[0..], text: {a[1]}[0..], one: ref {a[1]}[1] }}')
                self.made = True
            elif kind == 'mark': lines.append(f'{pad}mark(mut w.out, {self.words(a[0])})' if a[0] else f'{pad}poke(mut w.out)')
            elif kind == 'show': lines.append(f'{pad}show({self.words(a[0])})')
            elif kind == 'numbers': lines.append(f'{pad}print({a[0]}.at, {a[0]}.cur.at, {a[0]}.own[0], {a[0]}.buf.len)')
            elif kind == 'number': lines.append(f'{pad}print({a[0]}.at)')
            elif kind == 'twice': lines += [f'{pad}for _ in 0..2 {{', *self.text(a[0], depth + 1), pad + '}']
            elif kind == 'each':
                self.count += 1
                lines += [f'{pad}for x{self.count} in {self.words(a[0])} {{', f'{pad}    print(x{self.count})', *self.text(a[1], depth + 1), pad + '}']
            else: lines += [f'{pad}if {a[0]}.at % 2 == 1 {{', *self.text(a[1], depth + 1), pad + '} else {', *self.text(a[2], depth + 1), pad + '}']
        return lines


def examine(seed, backends=tuple(BACKENDS)):
    """(what happened, the finding or None) for one seed."""
    program = Program(seed)
    with tempfile.TemporaryDirectory() as work:
        code, message, typed = check(program.source, work)
        if typed is None:
            if code not in REFUSED: return 'refused', f'unexpected refusal: {code} {message}'
            return 'refused ' + code, f'a program that writes only records is refused: {code} {message}' if program.reads_only else None
        if program.stale: return 'accepted', 'a view is read after its storage was written: accepted'
        for backend in backends:
            found = attempt(backend, typed, work)
            if found != program.output: return 'accepted', f'{backend} prints {found!r}, the model {program.output!r}'
    return 'accepted, only records written' if program.reads_only else 'accepted, storage written', None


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
