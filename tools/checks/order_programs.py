#!/usr/bin/env python3
"""Random programs whose index and range operands have effects, compared with a model.

    python3 tools/checks/order_programs.py --seeds 0:200
    python3 tools/checks/order_programs.py --seed 7 --show

SPEC.md ("Evaluation and cleanup") reads operands left to right. A case indexes views, records,
arrays and text by calls that replace the very place which the index started from: closures, trait
methods, a `mut dyn` receiver, atomics, tasks on the pool and C functions. The model computes the
same tree from left to right with values that are copied when they are read. It shares nothing with
the compiler. A case that the checker refuses is counted by its code.

The accepted cases of some seeds are one program for the five backends of number_programs.py; its
input chooses between the cases that return and one that must trap. Cases with C functions are
native, debug and release: no other backend has a foreign call.
"""
import argparse
import collections
from copy import deepcopy
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks.number_programs import CHOSEN, Trap, differences, indented, native_runs  # noqa: E402
from tools.checks.number_programs import first_difference  # noqa: E402
from tools.checks.task_sharing import refusal  # noqa: E402

TOGETHER = 8  # accepted cases built as one program
EXPECTED = {'E112', 'E172'}  # an operand writes what another one still reads
REPEATABLE = re.compile(r'[\w.]+(\[[a-z]\w*\][\w.]*)*')  # the bases that an open range takes (E002)
BACKENDS = ('native', 'release', 'clang-wasm', 'direct-wasm')
ROWS = {'RL': [[10 * r + c + 1 for c in range(3)] for r in range(7)], 'RM': [[100 + 10 * r + c for c in range(3)] for r in range(3)], 'RS': [[200, 201, 202]]}
RECORDS = {'CL': [{'v': [20 * r + c + 3 for c in range(3)], 'k': r + 60, 'q': [[r + 1, r + 2], [r + 3, r + 4]]} for r in range(6)],
           'CS': [{'v': [150, 151, 152], 'k': 153, 'q': [[154, 155], [156, 157]]}]}
NAMES = {'NL': ['alpha', 'be', 'gamma', 'delta', 'eps'], 'NS': ['z']}
TEXTS = ['abcdefgh', 'xy', '', 'wxyzw', 'q', 'mnopqr']


def bytes3(v): return f'[3]u8 {{ {", ".join(map(str, v))} }}'


def record(r): return f'In {{ v: {bytes3(r["v"])}, k: {r["k"]}, q: [2][2]u8 {{ {", ".join("[2]u8 { %d, %d }" % tuple(x) for x in r["q"])} }} }}'


def table(name, ty, items): return f'const {name}: [{len(items)}]{ty} = [{len(items)}]{ty} {{ {", ".join(items)} }}'


# What a helper leaves in a B: views of one element, or of none.
SMALL = {'rows': ROWS['RS'], 'recs': RECORDS['CS'], 'names': NAMES['NS'], 'd': [], 's': '', 'arr': [5] * 3, 'grid': [[6] * 3] * 2}
SMALL_TEXT = ('B { rows: RS[0..], recs: CS[0..], names: NS[0..], d: "", s: "", arr: [3]u8 { 5, 5, 5 }, '
              'grid: [2][3]u8 { [3]u8 { 6, 6, 6 }, [3]u8 { 6, 6, 6 } }, at, k: 0 }')
PRELUDE = '\n'.join(['''import "base:mem"
import "base:atomic"
import "core:bytes"
import "core:host"
import "core:io"
error E { include mem.Error, include task.Error }
type In { v: [3]u8, k: u8, q: [2][2]u8 }''',
    *(table(name, '[3]u8', [*map(bytes3, rows)]) for name, rows in ROWS.items()),
    *(table(name, 'In', [*map(record, records)]) for name, records in RECORDS.items()),
    *(table(name, 'str', [f'"{x}"' for x in names]) for name, names in NAMES.items()),
    '''type B { rows: [][3]u8, recs: []In, names: []str, d: []u8, s: str, arr: [3]u8, grid: [2][3]u8, at: usize, k: usize }
type C { arr: [3]u8, at: usize }
type O { b: B, c: C, j: usize }
type Pair { a: [3]u8, n: usize, m: usize }
type Spot { x: usize, y: usize }
fn run(f: ref fn() -> usize) -> usize { return f() }
fn run_u8(f: ref fn() -> u8) -> u8 { return f() }
fn run_array(f: ref fn() -> [3]u8) -> [3]u8 { return f() }
fn run_str(f: ref fn() -> str) -> str { return f() }
fn run_error(f: ref fn() -> mem.Error!usize) -> mem.Error!usize { return f() }
fn set_at(b: mut B, at: usize, r: usize) -> usize { b.at = at b.arr[1] = 77 return r }
fn set_i(i: mut usize, v: usize, r: usize) -> usize { i = v return r }
fn set_s(s: mut str, r: usize) -> usize { s = "" return r }
fn set_g(g: mut [3][3]u8, r: usize) -> usize { g[1] = [3]u8 { 90, 91, 92 } g[2][1] = 93 return r }
fn set_b(b: mut B, at: usize, r: usize) -> usize { b = SMALL return r }
fn set_o(o: mut O, at: usize, r: usize) -> usize { o.b.at = at o.j = 0 return r }
fn sum_array(a: [3]u8, n: usize) -> usize { return a[0] as usize * 3 + a[1] as usize + a[2] as usize + n * 7 }
fn sum_ref(a: ref [3]u8, n: usize) -> usize { return a[0] as usize * 3 + a[1] as usize + a[2] as usize + n * 7 }
fn sum_bytes(a: []u8, n: usize) -> usize { mut t = a.len for x in a { t = t * 3 % 1009 + x as usize } return t + n * 7 }
fn sum_rows(a: [][3]u8, n: usize) -> usize { mut t = a.len for x in a { t = t * 3 % 1009 + x[1] as usize } return t + n * 7 }
fn sum_record(a: In, n: usize) -> usize { return a.k as usize + a.v[1] as usize * 3 + a.q[1][0] as usize + n * 7 }
fn sum_record_ref(a: ref In, n: usize) -> usize { return a.k as usize + a.v[1] as usize * 3 + a.q[1][0] as usize + n * 7 }
fn spot(y: usize) -> Spot { return Spot { x: 0, y } }
fn add3(a: usize, b: usize, c: usize) -> usize { return a * 5 + b * 3 + c }
fn sum_two(n: usize, a: []u8, m: usize, c: []u8) -> usize { return n * 5 + sum_bytes(a, m) + sum_bytes(c, 0) }
trait Shrink { fn shrink(self: mut Self, at: usize, r: usize) -> usize }
impl Shrink for B { fn shrink(self: mut Self, at: usize, r: usize) -> usize { self = SMALL return r } }
trait Move { fn move_to(self: mut Self, at: usize, r: usize) -> usize }
trait Total { fn total(self: ref Self, n: usize) -> usize }
impl Move for C { fn move_to(self: mut Self, at: usize, r: usize) -> usize { self.at = at self.arr[at] = 33 return r } }
impl Total for C { fn total(self: ref Self, n: usize) -> usize { return sum_array(self.arr, n) + self.at } }
fn through(v: mut dyn Move, at: usize, r: usize) -> usize { return Move.move_to(mut v, at, r) }
fn total_of(v: ref dyn Total, n: usize) -> usize { return Total.total(v, n) }
fn tick(a: ref atomic.AtomicCell(usize), by: usize) -> usize { return atomic.wrapping_add(usize, a, by, atomic.MemoryOrder.sequentially_consistent) % 3 }
fn spin(n: usize) -> usize { mut t = n for k in 0..300 { t = (t * 7 + 1) % 1009 } return t }
fn pooled(ex: task.Executor, b: mut B, a: ref atomic.AtomicCell(usize), at: usize, r: usize) -> E!usize {
    mut got = 0 as usize
    try task_scope tasks = task.scope(ex, task.Policy.join_all) {
        let one = try spawn tasks, set_b(mut b, at, r)
        let two = try spawn tasks, tick(a, at)
        let other = try spawn tasks, spin(at)
        got = try task.join(move one)
    }
    return got
}
fn gathered(ex: task.Executor, a: [][3]u8, n: usize) -> E!usize {
    mut got = 0 as usize
    try task_scope tasks = task.scope(ex, task.Policy.fail_fast) {
        let one = try spawn tasks, sum_rows(a, n)
        let other = try spawn tasks, spin(n)
        got = try task.join(move one)
    }
    return got
}'''.replace('SMALL', SMALL_TEXT), CHOSEN, ''])
FOREIGN = '''extern "C" fn order_poke(data: mut []u8, at: usize, value: u8, r: usize) -> usize;
extern "C" fn order_sum(data: []u8, n: usize) -> usize;
'''
FOREIGN_C = '''#include <stddef.h>
#include <stdint.h>
size_t order_poke(uint8_t *bytes, size_t len, size_t at, uint8_t value, size_t r) {
    size_t old = bytes[at % len];
    bytes[at % len] = value;
    return (old + r) % 3;
}
size_t order_sum(const uint8_t *bytes, size_t len, size_t n) {
    size_t t = len;
    for (size_t i = 0; i < len; i++) t = t * 3 % 1009 + bytes[i];
    return t + n * 7;
}
'''


def sum_array(a, n): return a[0] * 3 + a[1] + a[2] + n * 7


def sum_bytes(a, n):
    total = len(a)
    for x in a: total = total * 3 % 1009 + x
    return total + n * 7


def sum_rows(a, n): return sum_bytes([x[1] for x in a], n)


def sum_record(a, n): return a['k'] + a['v'][1] * 3 + a['q'][1][0] + n * 7


def shown(value): return str(value).lower() if isinstance(value, bool) else str(value)


def say(st, *values): st['out'].append(' '.join(map(shown, values)))


def shrink(owner, name, at): owner[name] = deepcopy({**SMALL, 'at': at, 'k': 0})


class Case:
    """text: the function case_INDEX. printed: its lines. trap: whether a check must stop it after them."""
    def __init__(self, seed, index):
        rng = random.Random(f'order:{seed}')
        trap = rng.random() < .12  # most random indexes leave the bounds somewhere, so the kind is chosen first
        for attempt in range(60):
            self.build(random.Random(f'order:{seed}:{attempt}'), index)
            if self.trap == trap: break

    def build(self, rng, index):
        self.rng, self.index, self.depth, self.vars, self.names = rng, index, 0, [], 0
        self.foreign = rng.random() < .25
        (b, b_value), (o, o_value), (c, c_value), (oc, oc_value) = self.new_b(False), self.new_b(False), self.new_c(), self.new_c()
        i, a, s = rng.randrange(3), rng.randrange(9), rng.choice(('abcdefgh', 'mnopqr'))
        g = [[rng.randrange(256) for _ in range(3)] for _ in range(3)]
        statements = [self.statement() for _ in range(rng.randint(1, 3))]
        state = {'b': deepcopy(b_value), 'o': {'b': deepcopy(o_value), 'c': oc_value, 'j': 1}, 'c': c_value, 'i': i, 's': s, 'g': g, 'a': a, 'out': []}
        head = [f'mut b = {b}', f'mut c = {c}', f'mut o = O {{ b: {o}, c: {oc}, j: 1 }}', f'mut i = {i} as usize', f'mut s: str = "{s}"',
                f'mut g = [3][3]u8 {{ {", ".join(map(bytes3, g))} }}', f'let a = atomic.cell(usize, {a})']
        self.trap = False
        try:
            for _, run in statements: run(state)
            say(state, state['b']['at'], state['o']['j'], state['i'], state['s'], state['g'][1][1], state['c']['at'], state['a'])
        except Trap: self.trap = True
        self.printed = state['out']
        body = [line for lines, _ in statements for line in lines] + ['print(b.at, o.j, i, s, g[1][1], c.at, atomic.load(usize, a, atomic.MemoryOrder.relaxed))']
        self.foreign = any('order_' in line for line in body)
        if self.foreign: body = ['unsafe {', *indented(body), '}']
        self.text = '\n'.join([f'fn case_{index}(ex: task.Executor) -> E!void {{', *indented(head + body), '}', ''])

    # Values. Every method from here on returns (text, function of the state).

    def pick(self, *options): return self.rng.choice([make for weight, make in options for _ in range(weight)])()

    def array(self): return [self.rng.randrange(256) for _ in range(3)]

    def new_b(self, small=None):
        r = self.rng
        small = r.random() < .65 if small is None else small
        rows, records, names = ('RS', 'CS', 'NS') if small else (r.choice(('RL', 'RM')), 'CL', 'NL')
        d, s = (r.choice(('', 'q', 'xy')), r.choice(('', 'q'))) if small else (r.choice(('abcdefgh', 'mnopqr')), r.choice(('abcdefgh', 'mnopqr')))
        arr, grid, at, k = self.array(), [self.array(), self.array()], r.randrange(3), r.randrange(3)
        text = (f'B {{ rows: {rows}[0..], recs: {records}[0..], names: {names}[0..], d: "{d}", s: "{s}", arr: {bytes3(arr)}, '
                f'grid: [2][3]u8 {{ {", ".join(map(bytes3, grid))} }}, at: {at}, k: {k} }}')
        return text, {'rows': ROWS[rows], 'recs': RECORDS[records], 'names': NAMES[names], 'd': list(d.encode()), 's': s, 'arr': arr, 'grid': grid, 'at': at, 'k': k}

    def new_c(self):
        arr, at = self.array(), self.rng.randrange(3)
        return f'C {{ arr: {bytes3(arr)}, at: {at} }}', {'arr': arr, 'at': at}

    # Effects.

    def change(self):
        """(local, statements that change it, function of the state) for the body of a closure."""
        r, n, m = self.rng, self.rng.randrange(3), self.rng.randrange(256)
        local = r.choice('bbbbooisgc')
        if local in 'bo' and r.random() < .7:
            text, value = self.new_b()
            if local == 'b': return 'b', f'b = {text}', lambda st: st.update(b=deepcopy(value))
            c, c_value = self.new_c()
            return 'o', f'o = O {{ b: {text}, c: {c}, j: {n} }}', lambda st: st.update(o={'b': deepcopy(value), 'c': deepcopy(c_value), 'j': n})
        if local == 'b':
            return r.choice((
                ('b', f'b.at = {n} b.k = {n}', lambda st: st['b'].update(at=n, k=n)),
                ('b', f'b.arr[{n}] = {m} b.grid[1] = [3]u8 {{ {m}, 1, 2 }}', lambda st: (st['b']['arr'].__setitem__(n, m), st['b']['grid'].__setitem__(1, [m, 1, 2]))),
                ('b', f'b.s = "" b.at = {n}', lambda st: st['b'].update(s='', at=n))))
        if local == 'o': return 'o', f'o.j = {n} o.b.at = {n} o.b.s = "q"', lambda st: (st['o'].update(j=n), st['o']['b'].update(at=n, s='q'))
        if local == 'i': return 'i', f'i = {n}', lambda st: st.update(i=n)
        if local == 'c': return 'c', f'c.at = {n} c.arr[{n}] = {m}', lambda st: (st['c'].update(at=n), st['c']['arr'].__setitem__(n, m))
        if local == 's':
            text = r.choice(TEXTS)
            return 's', f's = "{text}"', lambda st: st.update(s=text)
        row = self.array()
        return 'g', f'g[{n}] = {bytes3(row)}', lambda st: st['g'].__setitem__(n, list(row))

    def effect(self, kind='usize'):
        """A call that changes a local and gives a value of this kind."""
        r = self.rng
        if kind == 'usize' and r.random() < .6: return self.helper()
        local, change, run = self.change()
        tag = f'e{r.randrange(100)}' if r.random() < .3 else None
        body = change + (f' print("{tag}")' if tag else '')
        n = r.randrange(3)

        def value(st, make):
            run(st)
            if tag: say(st, tag)
            return make(st)

        def closure(function, answer): return f'{function}(fn [mut {local}]() {{ {body} {answer} }})'
        if kind == 'array':
            row = self.array()
            return closure('run_array', f'return {bytes3(row)}'), lambda st: value(st, lambda st: list(row))
        if kind == 'str':
            text = r.choice(TEXTS)
            return closure('run_str', f'return "{text}"'), lambda st: value(st, lambda st: text)
        if kind == 'u8': return closure('run_u8', f'return {n}'), lambda st: value(st, lambda st: n)
        roll = r.random()
        place = {'b': ('b.at', lambda st: st['b']['at']), 'o': ('o.j', lambda st: st['o']['j']), 'c': ('c.at', lambda st: st['c']['at']), 'i': ('i', lambda st: st['i'])}.get(local)
        if roll < .3 and place: return closure('run', f'return {place[0]}'), lambda st: value(st, place[1])
        if roll < .5: return f'(try {closure("run_error", f"return {n}")})', lambda st: value(st, lambda st: n)
        if roll < .7: return f'({closure("run_error", "fail mem.Error.OutOfMemory")} catch {n})', lambda st: value(st, lambda st: n)
        return closure('run', f'return {n}'), lambda st: value(st, lambda st: n)

    def helper(self):
        """A call that gets the place itself: mut, a mut dyn receiver, a cell, a task or C."""
        r, n, m = self.rng, self.rng.randrange(3), self.rng.randrange(3)
        name, owner, field = r.choice((('b', lambda st: st, 'b'), ('b', lambda st: st, 'b'), ('o.b', lambda st: st['o'], 'b')))

        def then(run): return lambda st: (run(st), n)[1]

        def move_to(st): st['c']['at'], st['c']['arr'][m] = m, 33

        def set_g(st): st['g'][1], st['g'][2][1] = [90, 91, 92], 93

        def mut():
            return r.choice((
                (f'set_b(mut {name}, {m}, {n})', then(lambda st: shrink(owner(st), field, m))),
                (f'Shrink.shrink(mut {name}, {m}, {n})', then(lambda st: shrink(owner(st), field, m))),
                (f'set_at(mut b, {m}, {n})', then(lambda st: (st['b'].update(at=m), st['b']['arr'].__setitem__(1, 77)))),
                (f'set_o(mut o, {m}, {n})', then(lambda st: (st['o']['b'].update(at=m), st['o'].update(j=0)))),
                (f'set_i(mut i, {m}, {n})', then(lambda st: st.update(i=m))), (f'set_s(mut s, {n})', then(lambda st: st.update(s=''))),
                (f'set_g(mut g, {n})', then(set_g))))

        def cell():
            by, value = self.index_value()
            order = r.choice(('relaxed', 'sequentially_consistent'))

            def add(st):
                more = value(st)
                old, st['a'] = st['a'], st['a'] + more
                return old % 3

            def swap(st):
                new = value(st)
                old, st['a'] = st['a'], new
                return old % 3
            return r.choice(((f'(atomic.wrapping_add(usize, a, {by}, atomic.MemoryOrder.{order}) % 3)', add), (f'tick(a, {by})', add),
                             (f'(atomic.swap(usize, a, {by}, atomic.MemoryOrder.{order}) % 3)', swap)))

        def pooled(st):
            shrink(owner(st), field, m)
            st['a'] += m
            return n

        def poke():
            place, find = r.choice((('b.arr', lambda st: st['b']['arr']), ('o.b.arr', lambda st: st['o']['b']['arr']), ('c.arr', lambda st: st['c']['arr']),
                                    ('g[1]', lambda st: st['g'][1])))
            value = r.randrange(256)

            def run(st):
                old, find(st)[m] = find(st)[m], value
                return (old + n) % 3
            return f'order_poke(mut {place}[0..3], {m}, {value}, {n})', run
        return self.pick((4, mut), (2, lambda: (f'through(dyn(Move, mut c), {m}, {n})', then(move_to))), (2, cell),
                         (1, lambda: (f'(try pooled(ex, mut {name}, a, {m}, {n}))', pooled)), (9 if self.foreign else 0, poke))

    # Places.

    def b(self): return self.rng.choice((('b', lambda st: st['b']), ('b', lambda st: st['b']), ('o.b', lambda st: st['o']['b'])))

    def c(self): return self.rng.choice((('c', lambda st: st['c']), ('o.c', lambda st: st['o']['c'])))

    def field(self, base, name): return f'{base[0]}.{name}', lambda st: deepcopy(base[1](st)[name])

    def element(self, base):
        at, index = self.index_value()

        def value(st):
            items, i = base[1](st), index(st)
            if not 0 <= i < len(items): raise Trap
            return deepcopy(items[i])
        return f'{base[0]}[{at}]', value

    def part(self, base):
        low, start = self.index_value()
        if REPEATABLE.fullmatch(base[0]) and self.rng.random() < .45:
            def rest(st):
                items, i = base[1](st), start(st)
                if not i <= len(items): raise Trap
                return items[i:]
            return f'{base[0]}[{low}..]', rest
        (high, end), more = self.index_value(), self.rng.randrange(1, 3)

        def value(st):
            items, i = base[1](st), start(st)
            j = end(st) + more
            if not i <= j <= len(items): raise Trap
            return items[i:j]
        return f'{base[0]}[{low}..{high} + {more}]', value

    def rows(self):
        found = self.field(self.b(), 'rows')
        return self.part(found) if self.rng.random() < .3 else found

    def one_record(self):
        found = self.field(self.b(), 'recs')
        return self.element(self.part(found) if self.rng.random() < .3 else found)

    def array_value(self):
        return self.pick((4, lambda: self.element(self.rows())), (3, lambda: self.field(self.one_record(), 'v')), (1, lambda: self.field(self.b(), 'arr')),
                         (1, lambda: self.field(self.c(), 'arr')), (1, lambda: self.element(self.field(self.b(), 'grid'))),
                         (1, lambda: self.element(('g', lambda st: deepcopy(st['g'])))))

    def str_value(self):
        return self.pick((2, lambda: self.field(self.b(), 's')), (2, lambda: self.element(self.field(self.b(), 'names'))), (1, lambda: ('s', lambda st: st['s'])))

    def bytes_value(self):
        def of_text():
            text, value = self.str_value()
            return f'view({text})', lambda st: list(value(st).encode())
        return self.pick((3, lambda: self.field(self.b(), 'd')), (2, lambda: self.part(self.field(self.b(), 'd'))), (2, of_text),
                         (1, lambda: self.part(of_text())), (2, lambda: self.part(self.array_value())))

    def u8_value(self):
        return self.pick((4, lambda: self.element(self.array_value())), (3, lambda: self.element(self.bytes_value())), (1, lambda: self.field(self.one_record(), 'k')),
                         (2, lambda: self.element(self.element(self.field(self.one_record(), 'q')))), (1, lambda: self.effect('u8')))

    # Numbers.

    def index_value(self):
        self.depth += 1
        try:
            if self.depth > 3: return self.atom()
            return self.pick((5, self.effect), (4, self.atom), (2, lambda: self.wrapped(self.number())), (3, lambda: self.field_of(self.effect())),
                             (1, lambda: self.operation(self.effect(), self.atom())), (1, lambda: self.operation(self.atom(), self.effect())))
        finally: self.depth -= 1

    def atom(self):
        n = self.rng.randrange(3)
        return self.rng.choice([
            (f'{n} as usize', lambda st: n), (f'{n} as usize', lambda st: n), ('b.at', lambda st: st['b']['at']), ('b.k', lambda st: st['b']['k']),
            ('o.j', lambda st: st['o']['j']), ('o.b.at', lambda st: st['o']['b']['at']), ('i', lambda st: st['i']), ('c.at', lambda st: st['c']['at']),
            ('(atomic.load(usize, a, atomic.MemoryOrder.relaxed) % 3)', lambda st: st['a'] % 3), *self.vars * 3])

    def wrapped(self, number):
        n = self.rng.choice((2, 3, 3, 4))
        return f'{number[0]} % {n}', lambda st: number[1](st) % n

    def field_of(self, number):
        """The same number as a field, so that the effect stands below a node that has none itself."""
        text, value = number
        return self.rng.choice((f'spot({text}).y', f'Spot {{ x: 0, y: {text} }}.y', f'RL[0..{text}].len')), value

    def operation(self, left, right):
        sign = self.rng.choice('+*|')

        def value(st):
            x = left[1](st)
            y = right[1](st)
            return x + y if sign == '+' else x * y if sign == '*' else x | y
        return f'({left[0]} {sign} {right[0]})', value

    def call(self, name, model, *operands, before=''):
        def value(st): return model(*[run(st) for _, run in operands])
        return f'{name}({before}{", ".join(text for text, _ in operands)})', value

    def number(self):
        self.depth += 1
        try:
            if self.depth > 4: return self.atom()

            def cast():
                text, value = self.u8_value()
                return f'({text} as usize)', value

            def length():
                text, value = self.rng.choice((self.rows, self.bytes_value, self.str_value))()
                return f'{text}.len', lambda st: len(value(st))

            def little():
                def read(a, n):
                    if n + 2 > len(a): raise Trap
                    return a[n] + 256 * a[n + 1]
                text, value = self.call('bytes.read_le', read, self.bytes_value(), self.index_value(), before='u16, ')
                return f'({text} as usize)', value

            def total():
                n, value = self.rng.choice((('2', lambda st: 2), ('i', lambda st: st['i'])))  # E171: no other argument may have an effect

                def run(st):
                    return sum_array(st['c']['arr'], value(st)) + st['c']['at']
                return f'total_of(dyn(Total, ref c), {n})', run

            def gathered():
                text, value = self.call('gathered', sum_rows, self.rows(), self.number(), before='ex, ')
                return f'(try {text})', value

            def two():
                return self.call('sum_two', lambda n, a, m, c: n * 5 + sum_bytes(a, m) + sum_bytes(c, 0), self.number(), self.bytes_value(), self.number(), self.bytes_value())
            return self.pick(
                (6, cast), (1, length), (2, self.effect), (2, self.atom), (3, lambda: self.operation(self.number(), self.number())),
                (1, lambda: self.call('sum_array', sum_array, self.array_value(), self.number())), (1, lambda: self.call('sum_ref', sum_array, self.array_value(), self.number())),
                (1, lambda: self.call('sum_bytes', sum_bytes, self.bytes_value(), self.number())), (1, lambda: self.call('sum_rows', sum_rows, self.rows(), self.number())),
                (1, lambda: self.call('sum_record', sum_record, self.one_record(), self.number())),
                (1, lambda: self.call('sum_record_ref', sum_record, self.one_record(), self.number())),
                (1, lambda: self.call('add3', lambda x, y, z: x * 5 + y * 3 + z, self.number(), self.number(), self.number())), (1, two), (1, little), (1, total), (1, gathered),
                (4 if self.foreign else 0, lambda: self.call('order_sum', sum_bytes, self.bytes_value(), self.number())))
        finally: self.depth -= 1

    def condition(self):
        def compare(left, right, signs):
            sign = self.rng.choice(signs)

            def value(st):
                x = left[1](st)
                y = right[1](st)
                return x == y if sign == '==' else x != y if sign == '!=' else x < y if sign == '<' else x <= y
            return f'{left[0]} {sign} {right[0]}', value

        def logic():
            (left, x), (right, y) = self.condition(), self.condition()
            if self.rng.random() < .5: return f'({left}) and ({right})', lambda st: x(st) and y(st)
            return f'({left}) or ({right})', lambda st: x(st) or y(st)
        same = ('==', '!=')
        return self.pick(
            (3, lambda: compare(self.number(), self.number(), ('==', '!=', '<', '<='))), (2, lambda: compare(self.bytes_value(), self.bytes_value(), same)),
            (2, lambda: compare(self.array_value(), self.pick((1, self.array_value), (1, lambda: self.effect('array'))), same)),
            (2, lambda: compare(self.str_value(), self.pick((1, self.str_value), (1, lambda: self.effect('str'))), same)), (1, logic))

    # Statements: (lines, function of the state).

    def statement(self):
        self.names += 1
        name = f'v{self.names}'
        simple = ((5, self.printing), (2, lambda: self.binding(name)), (3, self.branch), (4, lambda: self.literals(name)), (2, lambda: self.nested_target(name)),
                  (1, self.field_target), (3, lambda: self.loop(name)))
        nested = ((3, lambda: self.counted(name)), (3, lambda: self.guarded(name))) if len(self.vars) < 2 else ()
        return self.pick(*simple, *nested)

    def printing(self):
        numbers = [self.number() for _ in range(self.rng.choice((1, 1, 2, 3)))]
        return [f'print({", ".join(text for text, _ in numbers)})'], lambda st: say(st, *[value(st) for _, value in numbers])

    def binding(self, name):
        text, value = self.number()
        return [f'let {name} = {text}', f'print({name}, b.at)'], lambda st: say(st, value(st), st['b']['at'])

    def branch(self):
        text, value = self.condition()
        return [f'if {text} {{ print("yes") }} else {{ print("no") }}'], lambda st: say(st, 'yes' if value(st) else 'no')

    def literals(self, name):
        first, last = self.array_value(), self.array_value()
        if self.rng.random() < .5:
            number = self.number()

            def record(st):
                a, n, m = first[1](st), number[1](st), last[1](st)
                say(st, a[0], a[2], n, m[1])
            return [f'let {name} = Pair {{ a: {first[0]}, n: {number[0]}, m: {last[0]}[1] as usize }}', f'print({name}.a[0], {name}.a[2], {name}.n, {name}.m)'], record
        middle = self.pick((1, self.array_value), (1, lambda: self.effect('array')))

        def array(st):
            x, y, z = first[1](st), middle[1](st), last[1](st)
            say(st, x[0], y[1], z[2])
        return [f'let {name} = [3][3]u8 {{ {first[0]}, {middle[0]}, {last[0]} }}', f'print({name}[0][0], {name}[1][1], {name}[2][2])'], array

    def nested_target(self, name):
        (at, one), (inner, two), (text, value), sign = self.index_value(), self.index_value(), self.number(), self.rng.choice(('=', '+='))

        def run(st):
            i = one(st)
            if i >= 3: raise Trap
            j = two(st)
            if j >= 3: raise Trap
            x = value(st)
            if sign == '+=': x += 5
            if x != 5: say(st, i, j, x)
        return [f'mut {name} = [3][3]usize {{ repeat [3]usize {{ repeat 5 }} }}', f'{name}[{at}][{inner}] {sign} {text}',
                f'for x in 0..3 {{ for y in 0..3 {{ if {name}[x][y] != 5 {{ print(x, y, {name}[x][y]) }} }} }}'], run

    def field_target(self):
        (place, find), (at, index), (text, value), sign = self.b(), self.index_value(), self.effect('u8'), self.rng.choice(('=', '+='))

        def run(st):
            i = index(st)
            if i >= 3: raise Trap
            old, x = find(st)['arr'][i], value(st)
            x = x if sign == '=' else old + x
            if x > 255: raise Trap
            find(st)['arr'][i] = x
            say(st, *find(st)['arr'])
        return [f'{place}.arr[{at}] {sign} {text}', f'print({place}.arr[0], {place}.arr[1], {place}.arr[2])'], run

    def loop(self, name):
        rows = self.rng.random() < .4
        text, value = self.rows() if rows else self.bytes_value()

        def run(st):
            total = 1
            for x in value(st): total = (total * 5 + (x[1] if rows else x)) % 1009
            say(st, total)
        return [f'mut {name} = 1 as usize', f'for x in {text} {{ {name} = ({name} * 5 + x{"[1]" if rows else ""} as usize) % 1009 }}', f'print({name})'], run

    def counted(self, name):
        (place, find), view, limit = self.b(), self.rng.choice(('rows', 'd', 'names', 'recs')), self.rng.choice((8, 8, 2))
        self.vars.append((name, lambda st: st[name]))
        lines, run = self.statement()
        self.vars.pop()

        def every(st):
            for st[name] in range(min(len(find(st)[view]), limit)): run(st)
        return [f'for {name} in 0..{place}.{view}.len {{', *indented([f'if {name} == {limit} {{ break }}', *lines]), '}'], every

    def guarded(self, name):
        (text, value), (place, find), view = self.atom(), self.b(), self.rng.choice(('rows', 'd', 'names', 'recs'))
        self.vars.append((name, lambda st: st[name]))
        inside = [self.statement() for _ in range(2)]
        self.vars.pop()

        def run(st):
            st[name] = value(st)
            if st[name] < len(find(st)[view]):
                for _, step in inside: step(st)
        return [f'let {name} = {text}', f'if {name} < {place}.{view}.len {{', *indented([line for lines, _ in inside for line in lines]), '}'], run


def program(cases):
    """(program, output of the run with 0, outputs before the trap of the other runs)."""
    returning, trapping = [case for case in cases if not case.trap], [case for case in cases if case.trap]
    main = ['fn main(all: host.Host) -> E!void {', '    let ex = task.parallel(all)', '    let which = chosen(move all)', '    if which == 0 {',
            *(f'        try case_{case.index}(ex)' for case in returning), '    }',
            *(f'    if which == {number} {{ try case_{case.index}(ex) }}' for number, case in enumerate(trapping, 1)), '}', '']
    source = '\n'.join([PRELUDE + FOREIGN * any(case.foreign for case in cases), *(case.text for case in cases), *main])
    return source, ''.join(line + '\n' for case in returning for line in case.printed), [''.join(line + '\n' for line in case.printed) for case in trapping]


def native_differences(source, output, before, folder):
    """What the native programs with the C functions do otherwise than the model."""
    from tools.checks.conformance import checked
    from crank_lang.backends.c.backend import build
    from crank_lang.backends.c.native_build import host_target
    folder, found = Path(folder), []
    path, code, foreign = folder / 'main.crk', folder / 'foreign.c', folder / 'foreign.o'
    path.write_text(source, encoding='utf-8')
    code.write_text(FOREIGN_C, encoding='utf-8')
    subprocess.run(['clang', '-O1', '-c', str(code), '-o', str(foreign)], check=True, capture_output=True, timeout=300)
    for name in ('debug', 'release'):
        build(checked(path), folder / name, target='native', optimize=name == 'release', foreign_objects=(foreign,))
        for which, ((status, printed), wanted) in enumerate(zip(native_runs(folder / name / host_target().program_name, 1 + len(before)), [output, *before])):
            if (status, printed) != ('trap' if which else 'done', wanted): found.append(f'native {name}, choice {which}: {status}: {first_difference(printed, wanted)}')
    return found


def run(cases, folder, backends=BACKENDS):
    """What goes wrong when accepted cases, all with C functions or all without, run together."""
    if cases[0].foreign: return native_differences(*program(cases), folder)
    return differences(*program(cases), folder, backends=backends)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seeds', default='0:60')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--show', action='store_true', help='print the program of the seed and stop')
    parser.add_argument('--folder', help='where the programs are built (default: the folder for temporary files)')
    args = parser.parse_args(argv)
    low, high = (args.seed, args.seed + 1) if args.seed is not None else map(int, args.seeds.split(':'))
    if args.show:
        print(program([Case(low, low)])[0], end='')
        return 0
    counts, failed, waiting = collections.Counter(), 0, {True: [], False: []}

    def flush(cases):
        nonlocal failed
        if not cases: return
        with tempfile.TemporaryDirectory(dir=args.folder) as folder:
            try: found = run(cases, folder)
            except Exception as error: found = [f'{type(error).__name__}: {getattr(error, "stderr", None) or error}'[:1500]]
        for line in found: print(f'seeds {[case.index for case in cases]}: {line}', flush=True)
        failed += len(found)
        cases.clear()
    for seed in range(low, high):
        case = Case(seed, seed)
        with tempfile.TemporaryDirectory(dir=args.folder) as folder: refused = refusal(program([case])[0], folder)
        counts[refused[0] if refused else 'accepted'] += 1
        if refused is None:
            counts['with C functions'] += case.foreign
            counts['that trap'] += case.trap
            waiting[case.foreign].append(case)
            if len(waiting[case.foreign]) == TOGETHER: flush(waiting[case.foreign])
        elif refused[0] not in EXPECTED:
            failed += 1
            print(f'seed {seed}: {refused[0]} {refused[1][:300]}', flush=True)
    for cases in waiting.values(): flush(cases)
    print(dict(counts), f'{failed} problems')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
