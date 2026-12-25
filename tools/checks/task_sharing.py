#!/usr/bin/env python3
"""Random programs whose tasks share storage, compared with a model of who may touch what.

    python3 tools/checks/task_sharing.py --seeds 0:400
    python3 tools/checks/task_sharing.py --seed 7 --show

A case is one function with a task scope, sometimes with a scope inside it. Its tasks get
views, ref and mut lends of buffers, fields, array elements and numbers, owners by move,
atomic cells, closures, records with views, and buffers that grow in an arena. Between the
spawns the caller reads, writes, joins, replaces owners and allocates.

The model knows the exact place that each task may reach until its join. It says if two
parties touch one place at the same time and one of them writes ("race"), and otherwise
what the program prints. It follows "What tasks may share" of SPEC.md, not the compiler.

- a race that the compiler accepts is a finding;
- a program without one that is accepted must print what the model says on every backend and,
  with --threads 4, run without a report of the thread and the address sanitizer;
- a program without one that is refused is counted by its code; it measures precision.
"""
import argparse
import collections
from pathlib import Path
import random
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
SIZE = 48  # elements of a buffer, so that a task is worth a thread
TOGETHER = 6  # accepted cases that are built as one program

PRELUDE = '''import "base:mem"
import "base:atomic"
error E { include task.Error, include mem.Error, include mem.ArenaError }
type R { left: Buffer(i64), right: Buffer(i64), n: i64, c: [2]i64 }
type Cur { v: []i64, w: []i64 }
fn sum(x: []i64) -> i64 { mut t: i64 = 0 for k in 0..4 { for e in x { t = (t * 3 + e) % 1000003 } } return t }
fn sum2(c: Cur) -> i64 { return sum(c.v) + sum(c.w) }
fn sumr(r: ref R) -> i64 { return sum(view(r.left)) + sum(view(r.right)) + r.n + r.c[0] + r.c[1] }
fn suma(a: ref [4]i64) -> i64 { mut t: i64 = 0 for k in 0..50 { for e in a { t = (t * 3 + e) % 1000003 } } return t }
fn fill(x: mut []i64, by: i64) { for k in 0..4 { for i in 0..x.len { x[i] = (x[i] * 3 + by + i as i64) % 1000003 } } }
fn fillb(x: mut Buffer(i64), by: i64) { for k in 0..4 { for i in 0..x.len { x[i] = (x[i] * 3 + by + i as i64) % 1000003 } } }
fn bump(x: mut i64, by: i64) { for k in 0..200 { x = (x * 3 + by) % 1000003 } }
fn copy_to(x: mut []i64, y: []i64) { for k in 0..4 { for i in 0..x.len { x[i] = (x[i] + y[i % y.len]) % 1000003 } } }
fn add(c: ref atomic.AtomicCell(i64), by: i64) { for k in 0..100 { let _o = atomic.wrapping_add(i64, c, by, atomic.MemoryOrder.sequentially_consistent) } }
fn more(x: mut Buffer(i64), by: i64) -> E!void { for k in 0..60 { try buffer.push(mut x, by) } }
fn grown(x: Buffer(i64), by: i64) -> E!Buffer(i64) { mut y = move x for k in 0..60 { try buffer.push(mut y, by) } return move y }
fn carve(s: mut Arena, by: i64) -> E!i64 { let b = try buffer.fill(mut s, 40, by) return sum(view(b)) }
fn apply(f: ref fn(i64) -> i64) -> i64 { mut t: i64 = 0 for k in 0..200 as i64 { t = (t * 3 + f(k)) % 1000003 } return t }
fn poke(f: ref fn(i64)) { for k in 0..200 as i64 { f(k) } }
fn pair(x: mut []i64, y: mut []i64, by: i64, ex: task.Executor) -> E!void {
    try task_scope inner = task.scope(ex, task.Policy.join_all) {
        let p = try spawn inner, fill(mut x, by)
        let q = try spawn inner, fill(mut y, by + 1)
    }
}
fn made(s: mut Allocator, first: i64) -> E!Buffer(i64) {
    mut b = try buffer.reserve(i64, mut s, 48)
    for i in 0..48 as i64 { try buffer.push(mut b, first + i) }
    return move b
}
'''


class Race(Exception):
    """Two parties touch one place at the same time."""


def digest(x, start=0, rounds=4):
    for _ in range(rounds):
        for e in x: start = (start * 3 + e) % 1000003
    return start


def filled(x, by):
    x = list(x)
    for _ in range(4): x = [(e * 3 + by + i) % 1000003 for i, e in enumerate(x)]
    return x


def bumped(x, by):
    for _ in range(200): x = (x * 3 + by) % 1000003
    return x


def overlap(a, b):
    """Two places are paths; a pair in one is a range of elements and a number one element."""
    for p, q in zip(a, b):
        if p == q: continue
        if 'header' in (p, q): return False
        if type(p) is tuple or type(q) is tuple:
            (low, high), (first, last) = (x if type(x) is tuple else (x, x + 1) for x in (p, q))
            if low < last and first < high: continue
        return False
    return True


class Case:
    """The text of a function and, step by step, what the model says of it."""

    def __init__(self, seed, index):
        self.rng, self.names, self.index = random.Random(f'sharing:{seed}'), 0, index
        r = self.rng
        self.careful = r.random() < .75  # keeps to steps that are no race, if it finds one
        self.arena = {name: r.choice(('s1', 's1', 's2', 'heap')) for name in ('p1', 'p2')}
        self.state = {'a': [1, 2, 3, 4], 'b': [i + 5 for i in range(SIZE)], 'h': 7, 'k': 0,
                      'r': {'left': [i + 6 for i in range(SIZE)], 'right': [i + 7 for i in range(SIZE)], 'n': 3, 'c': [8, 9]},
                      'low': list(range(1, SIZE + 1)), 'high': list(range(2, SIZE + 2)),
                      'p1': [i + 11 for i in range(SIZE)], 'p2': [i + 12 for i in range(SIZE)]}
        self.gone, self.held, self.printed, self.race = set(), [], [], None
        self.version, self.views = collections.Counter(), {}
        lines = self.scope(0)
        if r.random() < .2: lines = ['if true {', *indented(lines), '}']
        name = f'case_{index}'
        shown = ['a[0], a[1], a[2], a[3], h, r.n, r.c[0], r.c[1]', 'atomic.load(i64, k, atomic.MemoryOrder.sequentially_consistent)',
                 'sum(view(low)), sum(view(high))', *(f'sum(view({p}))' for p in ('b', 'r.left', 'r.right', 'p1', 'p2') if p not in self.gone)]
        self.text = '\n'.join([f'fn {name}(ex: task.Executor, low: mut []i64, high: mut []i64) -> E!void {{', *indented([
            'mut heap = system_allocator()', 'mut s1 = try arena(mut heap, 65536)', 'mut s2 = try arena(mut heap, 65536)',
            'mut a = [4]i64 { 1, 2, 3, 4 }', 'mut h: i64 = 7', 'mut b = try made(mut heap, 5)', 'let k = atomic.cell(i64, 0)',
            'mut r = R { left: try made(mut heap, 6), right: try made(mut heap, 7), n: 3, c: [2]i64 { 8, 9 } }',
            f'mut p1 = try made(mut {self.arena["p1"]}, 11)', f'mut p2 = try made(mut {self.arena["p2"]}, 12)',
            *lines, *(f'print({part})' for part in shown)]), '}', ''])
        s = self.state
        self.say(*s['a'], s['h'], s['r']['n'], *s['r']['c'])
        self.say(s['k'])
        self.say(digest(s['low']), digest(s['high']))
        for path in (('b',), ('r', 'left'), ('r', 'right'), ('p1',), ('p2',)):
            if '.'.join(path) not in self.gone: self.say(digest(self.read(path)))

    def say(self, *values): self.printed.append(' '.join(map(str, values)))

    def fresh(self, prefix):
        self.names += 1
        return f'{prefix}{self.names}'

    # The storage.
    def read(self, path):
        value = self.state
        for part in path: value = value[slice(*part)] if type(part) is tuple else value[part]
        return value

    def write(self, path, value):
        holder = self.state
        for part in path[:-1]: holder = holder[part]
        if type(path[-1]) is tuple: holder[slice(*path[-1])] = value
        else: holder[path[-1]] = value

    def touch(self, path, mode, what):
        """mode: read, write, atomic, or arena (a step of an allocator that has no lock)."""
        for task, loans in self.held:
            for held, other in loans:
                if (mode == 'arena') != (other == 'arena') or mode == other and mode in {'read', 'atomic'}: continue
                if overlap(path, held): raise Race(f'{what} while {task} has {held} ({other})')

    def take(self, task, loans):
        for path, mode in loans: self.touch(path, mode, f'{task} takes {path} ({mode})')
        self.held.append((task, loans))

    # Places.
    def buffers(self): return [p for p in (('b',), ('r', 'left'), ('r', 'right'), ('p1',), ('p2',)) if '.'.join(p) not in self.gone]

    def slice_of(self, mutable):
        """(text, path) of a slice."""
        r = self.rng
        path = r.choice([*self.buffers(), ('low',), ('high',), *([('a',)] if r.random() < .3 else [])])
        name, size = '.'.join(path), len(self.read(path))
        if r.random() < .45:
            low, high = r.choice(((0, size // 2), (size // 2, size), (1, size)))
            return f'{name}[{low}..{high}]', (*path, (low, high))
        if mutable: return f'{name}[0..{size}]' if path[0] not in {'low', 'high'} else name, (*path, (0, size))
        if self.views and r.random() < .5:
            name = r.choice(list(self.views))
            path, version = self.views[name]
            if self.version[path] != version: raise Race(f'{name} shows storage that was released')
            return name, path
        return f'view({name})', path

    def number(self):
        return self.rng.choice((('h', ('h',)), ('r.n', ('r', 'n')), *((f'r.c[{i}]', ('r', 'c', i)) for i in (0, 1)), *((f'a[{i}]', ('a', i)) for i in range(4))))

    # Steps: each gives lines and changes the model.
    def spawn(self, scope):
        r, by = self.rng, self.rng.randint(1, 9)
        kind = r.choice(('sum', 'sum', 'sum2', 'sumr', 'suma', 'fill', 'fill', 'fillb', 'bump', 'bump', 'copy', 'add', 'more', 'more', 'grown', 'carve', 'apply', 'poke', 'pair'))
        task, loans, after, result = self.fresh('t'), [], [], None
        if kind == 'sum':
            text, path = self.slice_of(False)
            call, loans, work = f'sum({text})', [(path, 'read')], lambda: digest(self.read(path))
        elif kind == 'sum2':
            name, (one, first), (two, second) = self.fresh('cur'), self.slice_of(False), self.slice_of(False)
            after = [f'let {name}v = {one}', f'let {name}w = {two}', f'let {name} = Cur {{ v: {name}v, w: {name}w }}']
            call, loans, work = f'sum2({name})', [(first, 'read'), (second, 'read')], lambda: digest(self.read(first)) + digest(self.read(second))
        elif kind == 'sumr':
            if any(name.startswith('r.') for name in self.gone): raise Race('r is not whole')
            s = self.state['r']
            call, loans = 'sumr(r)', [(('r',), 'read')]
            work = lambda: digest(s['left']) + digest(s['right']) + s['n'] + sum(s['c'])
        elif kind == 'suma': call, loans, work = 'suma(a)', [(('a',), 'read')], lambda: digest(self.state['a'], 0, 50)
        elif kind == 'fill':
            text, path = self.slice_of(True)
            call, loans, work = f'fill(mut {text}, {by})', [(path, 'write')], lambda: self.write(path, filled(self.read(path), by))
        elif kind == 'fillb':
            path = r.choice(self.buffers())
            call, loans, work = f'fillb(mut {".".join(path)}, {by})', [(path, 'write')], lambda: self.write(path, filled(self.read(path), by))
        elif kind == 'bump':
            text, path = self.number()
            call, loans, work = f'bump(mut {text}, {by})', [(path, 'write')], lambda: self.write(path, bumped(self.read(path), by))
        elif kind == 'copy':
            (one, first), (two, second) = self.slice_of(True), self.slice_of(False)
            if overlap(first, second): raise Race('one call reads what it writes')
            call, loans = f'copy_to(mut {one}, {two})', [(first, 'write'), (second, 'read')]

            def work():
                x, y = list(self.read(first)), self.read(second)
                for _ in range(4): x = [(e + y[i % len(y)]) % 1000003 for i, e in enumerate(x)]
                self.write(first, x)
        elif kind == 'add': call, loans, work = f'add(k, {by})', [(('k',), 'atomic')], lambda: self.write(('k',), self.read(('k',)) + 100 * by)
        elif kind == 'more':
            path = r.choice(self.buffers())
            home = self.arena.get(path[0])
            call, loans = f'more(mut {".".join(path)}, {by})', [(path, 'write'), *([((home,), 'arena')] if home in {'s1', 's2'} else [])]
            work = lambda: self.write(path, self.read(path) + [by] * 60)
            if '.'.join(path) in {'.'.join(p) for p, _ in self.views.values()}: self.version[path] += 1
        elif kind == 'grown':
            path = r.choice([p for p in self.buffers() if len(p) == 1] or [('gone',)])
            if path == ('gone',): raise Race('nothing to move')
            home, name = self.arena.get(path[0]), path[0]
            self.touch(path, 'write', f'the caller moves {name}')
            call, loans = f'grown(move {name}, {by})', [((home,), 'arena')] if home in {'s1', 's2'} else []
            self.gone.add(name)
            self.version[path] += 1
            value = self.read(path) + [by] * 60
            work = lambda: value
            result = 'buffer'
        elif kind == 'carve':
            home = r.choice(('s1', 's2'))
            call, loans, work = f'carve(mut {home}, {by})', [((home,), 'arena')], lambda: digest([by] * 40)
        elif kind == 'apply':
            text, path, read = r.choice((('r', ('r',), 'r.n + r.right[0]'), ('h', ('h',), 'h'), ('a', ('a',), 'a[1]'), ('b', ('b',), 'b[3]')))
            if text in self.gone or text == 'r' and any(n.startswith('r.') for n in self.gone): raise Race('moved')
            call, loans = f'apply(fn [ref {text}](x) {{ return x + {read} }})', [(path, 'read')]

            def work():
                s, t = self.state, 0
                at = {'r': lambda: s['r']['n'] + s['r']['right'][0], 'h': lambda: s['h'], 'a': lambda: s['a'][1], 'b': lambda: s['b'][3]}[text]()
                for i in range(200): t = (t * 3 + i + at) % 1000003
                return t
        elif kind == 'poke':
            text, path, place, spot = r.choice((('r', ('r',), 'r.n', ('r', 'n')), ('h', ('h',), 'h', ('h',)), ('a', ('a',), 'a[1]', ('a', 1))))
            if text == 'r' and any(n.startswith('r.') for n in self.gone): raise Race('moved')
            call, loans = f'poke(fn [mut {text}](x) {{ {place} = ({place} * 3 + x) % 1000003 }})', [(path, 'write')]

            def work():
                value = self.read(spot)
                for i in range(200): value = (value * 3 + i) % 1000003
                self.write(spot, value)
        else:
            (one, first), (two, second) = self.slice_of(True), self.slice_of(True)
            if overlap(first, second): raise Race('one call has a place twice')
            call, loans = f'pair(mut {one}, mut {two}, {by}, ex)', [(first, 'write'), (second, 'write')]

            def work():
                self.write(first, filled(self.read(first), by))
                self.write(second, filled(self.read(second), by + 1))
        self.take(task, loans)
        value = work()
        return task, result, value, [*after, f'let {task} = try spawn {scope}, {call}']

    def join(self, waiting, at):
        task, result, value = waiting.pop(at)
        self.held = [(name, loans) for name, loans in self.held if name != task]
        if value is None: return [f'try task.join(move {task})']
        got = self.fresh('g')
        self.say('got', digest(value) if result else value)
        return [f'let {got} = try task.join(move {task})', f'print("got", {f"sum(view({got}))" if result else got})']

    def caller(self):
        """What the code beside the tasks does itself."""
        r, kind = self.rng, self.rng.choice(('read', 'read', 'write', 'write', 'number', 'view', 'replace', 'push', 'load', 'carve', 'closure', 'block'))
        if kind == 'read':
            text, path = self.slice_of(False)
            self.touch(path, 'read', f'the caller reads {text}')
            self.say(digest(self.read(path)))
            return [f'print(sum({text}))']
        if kind == 'write':
            path = r.choice([*self.buffers(), ('low',), ('high',)])
            at, name = r.randrange(SIZE), '.'.join(path)
            self.touch((*path, at), 'write', f'the caller writes {name}[{at}]')
            self.write((*path, at), 77)
            return [f'{name}[{at}] = 77']
        if kind == 'number':
            text, path = self.number()
            self.touch(path, 'write', f'the caller writes {text}')
            if r.random() < .5:
                self.write(path, self.read(path) + 1)
                return [f'{text} += 1']
            self.say(self.read(path))
            self.write(path, 5)
            return [f'print({text})', f'{text} = 5']
        if kind == 'view':
            path, name = r.choice(self.buffers()), self.fresh('v')
            self.touch((*path, 'header'), 'read', f'the caller takes a view of {path}')
            self.views[name] = path, self.version[path]
            return [f'let {name} = view({".".join(path)})']
        if kind == 'replace':
            path = r.choice([p for p in self.buffers()])
            home = self.arena.get(path[0], 'heap')
            self.touch(path, 'write', f'the caller replaces {path}')
            if home != 'heap': self.touch((home,), 'arena', f'the caller allocates in {home}')
            self.write(path, [40 + i for i in range(SIZE)])
            self.version[path] += 1
            return [f'{".".join(path)} = try made(mut {home}, 40)']
        if kind == 'push':
            path = r.choice(self.buffers())
            home = self.arena.get(path[0], 'heap')
            self.touch(path, 'write', f'the caller grows {path}')
            if home != 'heap': self.touch((home,), 'arena', f'the caller grows a buffer of {home}')
            self.write(path, self.read(path) + [6] * 60)
            self.version[path] += 1
            return [f'try more(mut {".".join(path)}, 6)']
        if kind == 'load': return ['let _l = atomic.load(i64, k, atomic.MemoryOrder.sequentially_consistent)']
        if kind == 'carve':
            home = r.choice(('s1', 's2'))
            self.touch((home,), 'arena', f'the caller allocates in {home}')
            self.say(digest([4] * 40))
            return [f'print(try carve(mut {home}, 4))']
        if kind == 'closure':
            self.touch(('h',), 'write', 'the caller lends h')
            value = self.state['h']
            for i in range(200): value = (value * 2 + i) % 1000003
            self.state['h'] = value
            return ['poke(fn [mut h](x) { h = (h * 2 + x) % 1000003 })']
        home, name = r.choice(('s1', 's2', 'heap')), self.fresh('q')
        if home != 'heap': self.touch((home,), 'arena', f'a block allocates in {home}')
        self.say(digest([i + 9 for i in range(SIZE)]))
        return ['if true {', f'    let {name} = try made(mut {home}, 9)', f'    print(sum(view({name})))', '}']

    def attempt(self, make):
        """A step; a careful case tries again when the step is a race, another one keeps the first race and goes on."""
        for _ in range(12):
            choices = self.rng.getstate()
            before = (_copy(self.state), set(self.gone), list(self.held), list(self.printed), self.version.copy(), dict(self.views), self.names)
            try: return make()
            except Race as race:
                fake = str(race) in {'moved', 'r is not whole', 'nothing to move', 'one call reads what it writes', 'one call has a place twice'}
                state = self.state, self.gone, self.held, self.printed, self.version, self.views, self.names = before
                if not self.careful and not fake and self.race is None:
                    self.race = str(race)
                    self.rng.setstate(choices)
                    return self.forced(make, race)
        return None

    def forced(self, make, race):
        """The racing step itself: the same choices again, without the check."""
        self.touch = lambda *_: None
        try: return make()
        except Race: return None
        finally: del self.touch

    def scope(self, depth):
        r, name, lines, waiting = self.rng, self.fresh('w'), [], []
        views, held = dict(self.views), list(self.held)
        for _ in range(r.randint(2, 6)):
            roll = r.random()
            if roll < .55 or not waiting:
                made = self.attempt(lambda: self.spawn(name))
                if made is None: continue
                task, result, value, text = made
                waiting.append((task, result, value))
                lines += text
            elif roll < .7: lines += self.join(waiting, r.randrange(len(waiting)))
            elif roll < .78 and depth == 0: lines += self.scope(1)
            else: lines += self.attempt(self.caller) or []
        for at in range(len(waiting) - 1, -1, -1):
            if waiting[at][1] or r.random() < .4: lines += self.join(waiting, at)
        self.held, self.views = held, views
        return [f'try task_scope {name} = task.scope(ex, task.Policy.join_all) {{', *indented(lines), '}']


def _copy(value):
    if type(value) is dict: return {key: _copy(item) for key, item in value.items()}
    return list(value) if type(value) is list else value


def indented(lines): return ['    ' + line for line in lines]


def program(cases):
    main = ['fn main(all: Host) -> E!void {', '    mut heap = system_allocator()', '    let ex = task.parallel(all)']
    for case in cases:
        main += ['    if true {', '        mut low = try made(mut heap, 1)', '        mut high = try made(mut heap, 2)',
                 f'        print("case", {case.index})', f'        try case_{case.index}(ex, mut low[0..48], mut high[0..48])', '    }']
    return '\n'.join([PRELUDE, *(case.text for case in cases), *main, '    print(live_allocations())', '}', ''])


def expected(cases): return ''.join(line + '\n' for case in cases for line in (f'case {case.index}', *case.printed)) + '0\n'


def refusal(source, folder):
    """The code and message of the first error, or None."""
    from tools.checks.ownership_programs import check
    code, message, _ = check(source, folder)
    return None if code == 'ok' else (code, message)


def run(cases, folder, sanitizers):
    """What goes wrong when accepted cases run together."""
    from tools.checks.fuzz_differential import execute
    from tools.checks.task_exits import threaded
    folder, wanted, found = Path(folder), expected(cases), []
    for name, result in execute(program(cases), folder, steps=20_000_000).items():
        if result != {'status': 'exit:0', 'output': wanted.encode()}: found.append(f'{name}: {result["status"]}: {first_difference(result["output"].decode(), wanted)}')
    for name, code, output, report in threaded(folder / 'main.crk', folder / 'threaded', sanitizers) if sanitizers else ():
        if code is None: found.append(f'{name}: not available: {report[:200]}')
        elif code or output.decode() != wanted: found.append(f'{name}: exit {code}: {first_difference(output.decode(), wanted)} {report[:1500].decode(errors="replace")}')
    return found


def first_difference(got, wanted):
    for at, (a, b) in enumerate(zip(got.splitlines() + ['(end)'], wanted.splitlines() + ['(end)'])):
        if a != b: return f'line {at}: {a!r}, the model says {b!r}'
    return 'same output'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seeds', default='0:60')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--show', action='store_true', help='print the program of the seed and stop')
    parser.add_argument('--check-only', action='store_true', help='compile, and run nothing')
    parser.add_argument('--sanitize', action='append', help='default: thread, and address,undefined')
    parser.add_argument('--folder', help='where the programs are built (default: the folder for temporary files)')
    args = parser.parse_args(argv)
    low, high = (args.seed, args.seed + 1) if args.seed is not None else map(int, args.seeds.split(':'))
    if args.show:
        case = Case(low, low)
        print(program([case]), end='')
        print(f'// {case.race or "no race"}')
        return 0
    counts, failed, waiting = collections.Counter(), 0, []

    def flush():
        nonlocal failed
        if not waiting: return
        with tempfile.TemporaryDirectory(dir=args.folder) as folder:
            try: found = run(waiting, folder, args.sanitize or ['thread', 'address,undefined'])
            except Exception as error: found = [f'{type(error).__name__}: {getattr(error, "stderr", None) or error}'[:1500]]
        for line in found: print(f'seeds {[case.index for case in waiting]}: {line}', flush=True)
        counts['run'] += len(waiting)
        failed += len(found)
        waiting.clear()
    for seed in range(low, high):
        case = Case(seed, seed)
        with tempfile.TemporaryDirectory(dir=args.folder) as folder: refused = refusal(program([case]), folder)
        counts[('race ' if case.race else 'no race ') + (refused[0] if refused else 'accepted')] += 1
        if refused and refused[0] not in {'E172', 'E160', 'E112', 'E715'}: print(f'seed {seed}: {refused[0]} {refused[1][:300]}', flush=True)
        if refused: continue
        if case.race:
            failed += 1
            print(f'seed {seed}: accepted, but {case.race}', flush=True)
        elif not args.check_only:
            waiting.append(case)
            if len(waiting) == TOGETHER: flush()
    flush()
    print(dict(counts), f'{failed} problems')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
