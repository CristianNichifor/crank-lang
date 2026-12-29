#!/usr/bin/env python3
"""Random programs whose views, references and records with references go stale, against a model of pointers.

    python3 tools/checks/stale_views.py --seeds 0:20
    python3 tools/checks/stale_views.py --seed 7

A function owns records with buffers and arrays, an array of such records and an enum with a payload. It makes
views and references of them, keeps these in records, passes them through functions, traits of one place, closures,
errors and match arms, and writes to the owners at any moment: by a call, a sibling argument, an assignment, in a
loop, a branch or a closure. In the model a view knows which version of its storage it was made from. Each write
gives a new version, and a read of an older one is unsafe.

One seed gives cases of two kinds: random programs, of which some are unsafe, and directed ones, that make a
value, write what it shows and read it. A finding is shrunk by statements and by parts of expressions.
"""
import collections
from pathlib import Path
import random
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import batches  # noqa: E402

RANDOM, DIRECTED = 10, 10  # cases of a seed
PRELUDE = '''import "base:mem"
error Error { include mem.Error, No, Bad { at: u64 } }
type P { x: u64, y: u64 }
type M { id: u64, names: Buffer(u8), arr: [4]u8 }
type R { m: M, k: M, v: Buffer(u8), n: u64 }
type K { m: ref M }
type KB { m: ref M, arr: [4]u8, n: u64 }
type TW { a: ref M, b: ref M }
type NK { k: K, s: []u8, n: u64 }
type RR { r: ref R }
type CN { n: ref u64 }
type B { s: []u8, arr: [4]u8, n: u64 }
fn mk(i: u8) -> Error!M { mut h = system_allocator() return M { id: i as u64, names: try buffer.fill(mut h, 3, i), arr: [4]u8 { i, i + 1, i + 2, i + 3 } } }
fn bf(i: u8) -> Error!Buffer(u8) { mut h = system_allocator() return try buffer.fill(mut h, 3, i) }
fn mr(i: u8) -> Error!R { return R { m: try mk(i), k: try mk(i + 10), v: try bf(i + 20), n: i as u64 } }
fn ml(i: u8) -> Error!Buffer(M) { mut h = system_allocator() mut l = try buffer.reserve(M, mut h, 2) try buffer.push(mut l, try mk(i)) try buffer.push(mut l, try mk(i + 10)) return move l }
fn grow(b: mut Buffer(u8)) -> usize { for _ in 0..40 { buffer.push(mut b, 200) catch return 0 } return 0 }
fn growl(b: mut Buffer(M)) -> usize { for _ in 0..5 { let e = mk(77) catch |e| { return 0 } buffer.push(mut b, move e) catch return 0 } return 0 }
fn poke(a: mut []u8) -> usize { a[0] = 99 return 0 }
fn bump(m: mut M) -> usize { let z = grow(mut m.names) m.arr[0] = 98 m.id += 1 return 0 }
fn show(v: []u8) { mut s: u64 = 0 for x in v { s += x as u64 } print(v.len, s) }
fn total(v: []u8) -> u64 { mut s: u64 = 0 for x in v { s += x as u64 } return s }
fn names(k: ref K) -> []u8 { return view(k.m.names) }
fn arrof(m: ref M) -> []u8 { return m.arr[0..] }
fn namesof(m: ref M) -> []u8 { return view(m.names) }
fn idv(v: []u8) -> []u8 { return v }
fn idg(comptime T: Type, v: []T) -> []T { return v }
fn tried(v: []u8, n: u64) -> Error![]u8 { if n > 1000 { fail Error.Bad { at: n } } return v }
fn pick(v: []u8, w: []u8, c: bool) -> []u8 { if c { return v } return w }
fn even(v: []u8, w: []u8, n: u64) -> []u8 { if n == 0 { return v } return odd(w, v, n - 1) }
fn odd(v: []u8, w: []u8, n: u64) -> []u8 { if n == 0 { return w } return even(w, v, n - 1) }
fn sof(k: ref NK) -> []u8 { return k.s }
fn nof(k: ref NK) -> []u8 { return view(k.k.m.names) }
fn own(k: ref KB) -> []u8 { return k.arr[0..] }
fn eith(k: ref KB, c: bool) -> []u8 { if c { return k.arr[0..] } return k.m.arr[0..] }
fn ownb(b: ref B) -> []u8 { return b.arr[0..] }
fn datb(b: ref B) -> []u8 { return b.s }
fn rrv(r: ref RR) -> []u8 { return view(r.r.v) }
fn mref(k: ref K) -> ref M { return k.m }
fn mkb(k: ref KB) -> ref M { return k.m }
fn mtw(t: ref TW, c: bool) -> ref M { if c { return t.a } return t.b }
fn rrm(r: ref RR) -> ref M { return ref r.r.m }
fn choose(a: ref M, b: ref M, c: bool) -> ref M { if c { return ref a } return ref b }
fn rmof(r: ref R) -> ref M { return ref r.m }
fn kmk(m: ref M) -> K { return K { m: ref m } }
fn again(k: ref K) -> K { return K { m: ref k.m } }
fn kerr(m: ref M, n: u64) -> Error!K { if n > 1000 { fail Error.Bad { at: n } } return K { m: ref m } }
fn kodd(a: ref M, b: ref M, n: u64) -> K { if n == 0 { return K { m: ref a } } return kodd(b, a, n - 1) }
fn kbmk(m: ref M, n: u64) -> KB { return KB { m: ref m, arr: [4]u8 { 5, 6, 7, 8 }, n } }
fn twmk(a: ref M, b: ref M) -> TW { return TW { a: ref a, b: ref b } }
fn nkmk(m: ref M, s: []u8) -> NK { return NK { k: K { m: ref m }, s, n: 1 } }
fn rrmk(r: ref R) -> RR { return RR { r: ref r } }
fn cn(n: ref u64) -> CN { return CN { n: ref n } }
fn cid(m: ref M) -> CN { return CN { n: ref m.id } }
fn ckb(k: ref KB) -> CN { return CN { n: ref k.n } }
fn bmk(s: []u8) -> B { return B { s, arr: [4]u8 { 1, 2, 3, 4 }, n: 0 } }
fn step(b: mut B) -> usize { b.arr[1] = b.s[0] b.n += 1 return 0 }
fn cut(b: mut B) -> usize { b = B { s: "zz", arr: [4]u8 { 9, 9, 9, 9 }, n: 7 } return 0 }
fn put(b: mut Buffer(u8), v: []u8) { let z = grow(mut b) show(v) }
fn tup(v: []u8, b: mut Buffer(u8)) { let z = grow(mut b) show(v) }
fn puta(b: mut []u8, v: []u8) { let z = poke(mut b) show(v) }
fn tupm(v: []u8, m: mut M) { let z = bump(mut m) show(v) }
fn putk(m: mut M, k: K) { let z = bump(mut m) show(view(k.m.names)) }
fn tukm(k: ref KB, m: mut M) { let z = bump(mut m) show(k.m.arr[0..]) }
fn shn(v: []u8, n: usize) { show(v) print(n) }
fn shk(k: K, n: usize) { show(k.m.arr[0..]) print(n) }
fn shr(m: ref M, n: usize) { show(view(m.names)) print(n) }
fn shp(p: P, m: mut M) { let z = bump(mut m) print(p.x, p.y) }
fn shq(m: mut M, p: P) { let z = bump(mut m) print(p.x, p.y) }
fn each(n: u64, f: ref fn(u64)) { for i in 0..n { f(i) } }
fn call0(f: ref fn() -> []u8) -> []u8 { return f() }
fn appk(k: ref M, f: ref fn(ref M) -> u64) { print(f(ref k)) }
enum En { A(u64), B(Buffer(u8)), C { x: u64, b: Buffer(u8) } }
type ME { e: En, n: u64 }
type KE { m: ref ME, n: u64 }
fn me() -> Error!ME { return ME { e: En.C { x: 1, b: try bf(71) }, n: 5 } }
fn kem(m: ref ME) -> KE { return KE { m: ref m, n: 1 } }
fn pay(e: ref En) -> []u8 { match borrow e { En.A(_) { return "" } En.B(b), En.C { x: _, b } { return view(b) } } }
fn payk(k: ref KE) -> []u8 { return pay(k.m.e) }
fn wipe(m: mut ME) -> usize { m.e = En.A(4) return 0 }
enum Pay { T([]u8), D { a: []u8, b: []u8 }, E }
fn mkt(a: []u8) -> Pay { return Pay.T(a) }
fn mkd(a: []u8, b: []u8) -> Pay { return Pay.D { a, b } }
fn ptx(p: ref Pay) -> []u8 { match borrow p { Pay.T(a), Pay.D { a: _, b: a } { return a } Pay.E { return "" } } }
'''
PLACES = [('m',), ('r', 'm'), ('r', 'k'), ('l', 0), ('l', 1)]  # of type M
GROWN = [200] * 40


class Stale(Exception): pass


class Skip(Exception): """The case has no meaning in the model, such as a name that a smaller program no longer declares."""


class Left(Exception): """A return."""


def placed(place): return place[0] + ''.join(f'[i{part}]' if isinstance(part, int) else f'.{part}' for part in place[1:])


class Memory:
    """Storage by place, with the version that its last write gave it.

    A view is (place, version); a reference is (place, {place of a part: version}). A record is a dict of these,
    and 'home' is the place of what it holds itself: 'arr' and 'n'.
    """

    def __init__(self):
        self.bytes, self.version, self.names, self.output = {}, {}, {}, []
        self.writes = self.homes = 0
        self.temporary = []  # homes that end with the statement
        self.record(('m',), 1)
        self.whole_r(21)
        self.record(('l', 0), 51)
        self.record(('l', 1), 61)
        self.write(('en', 'b'), [71] * 3)

    def write(self, place, content):
        self.writes += 1
        self.bytes[place], self.version[place] = content, self.writes

    def record(self, place, i):
        self.write((*place, 'id'), i)
        self.write((*place, 'names'), [i] * 3)
        self.write((*place, 'arr'), [i, i + 1, i + 2, i + 3])

    def whole_r(self, i):
        self.record(('r', 'm'), i)
        self.record(('r', 'k'), i + 10)
        self.write(('r', 'v'), [i + 20] * 3)

    def read(self, view):
        place, version = view
        if self.version.get(place) != version: raise Stale(place)
        return self.bytes[place]

    def show(self, view):
        content = self.read(view)
        self.output.append(f'{len(content)} {sum(content)}')

    def now(self, *place): return place, self.version[place]

    def ref(self, place): return place, {part: version for part, version in self.version.items() if part[:len(place)] == place}

    def named(self, name):
        if name not in self.names: raise Skip
        return self.names[name]

    def homed(self, record, temporary=True):
        """The record with a place for what it holds itself."""
        if 'home' in record: return record
        self.homes += 1
        home = (f'#{self.homes}',)
        for field in ('arr', 'n'):
            if field in record: self.write((*home, field), record[field])
        if temporary: self.temporary.append(home)
        return record | {'home': home}

    def copied(self, record):
        held = {field: self.bytes[(*record['home'], field)] for field in ('arr', 'n') if field in record} if 'home' in record else {}
        return {field: value for field, value in record.items() if field != 'home'} | held

    def own(self, record, field):
        place = (*self.homed(record)['home'], field)
        return place, self.version[place]

    def end_temporaries(self):
        for home in self.temporary:
            for place in self.version:
                if place[:1] == home: self.version[place] = -1
        self.temporary = []


def part(ref, *field):
    """A view of a part of what a reference shows, as old as the reference."""
    place = (*ref[0], *field)
    return place, ref[1].get(place)


# Expressions. The types are V (a view of bytes), Q (`ref M`) and the records and enums of the prelude. An
# expression is ('var', name) or (operation, *arguments); a kind of argument is a type, or
# '=K' the name of a variable of a type, 'place', 'flag' and 'small'.

Operation = collections.namedtuple('Operation', 'result kinds text value')
OPERATIONS = {}


def operation(result, kinds, text, value):
    """`text` is a format, or the name of a function that takes the arguments as they are."""
    kinds = kinds.split()
    shown = text if ' ' in text or '{' in text or '(' in text else f'{text}({", ".join(f"{{{i}}}" for i in range(len(kinds)))})'
    OPERATIONS[f'{text} {" ".join(kinds)}'] = Operation(result, kinds, shown, value)


def swapped(a, b, n): return b if n % 2 else a


def picked(a, b, first): return a if first else b


operation('V', 'place', 'view({0}.names)', lambda s, p: s.now(*p, 'names'))
operation('V', 'place', '{0}.arr[0..]', lambda s, p: s.now(*p, 'arr'))
operation('V', '', 'view(r.v)', lambda s: s.now('r', 'v'))
for holder in ('=K', '=KB'):
    operation('V', holder, 'view({0}.m.names)', lambda s, k: part(k['m'], 'names'))
    operation('V', holder, '{0}.m.arr[0..]', lambda s, k: part(k['m'], 'arr'))
    operation('V', holder, 'call0(fn [ref {0}]() {{ return view({0}.m.names) }})', lambda s, k: part(k['m'], 'names'))
    operation('Q', holder, '{0}.m', lambda s, k: k['m'])
    operation('K', holder, 'K {{ m: ref {0}.m }}', lambda s, k: {'m': k['m']})
for holder in ('=KB', '=B'): operation('V', holder, '{0}.arr[0..]', lambda s, k: s.own(k, 'arr'))
for holder in ('=NK', '=B'): operation('V', holder, '{0}.s', lambda s, k: k['s'])
operation('V', '=V', 'call0(fn [copy {0}]() {{ return {0} }})', lambda s, v: v)
operation('V', '', 'call0(fn [ref r]() {{ return view(r.v) }})', lambda s: s.now('r', 'v'))
operation('V', '', 'call0(fn [ref m]() {{ return view(m.names) }})', lambda s: s.now('m', 'names'))
operation('V', '', 'pay(en.e)', lambda s: s.now('en', 'b'))
operation('V', 'V', 'idv', lambda s, v: v)
operation('V', 'V', 'idg(u8, {0})', lambda s, v: v)
operation('V', 'V', '(try tried({0}, 3))', lambda s, v: v)
operation('V', 'V V flag', 'pick', lambda s, v, w, c: picked(v, w, c))
operation('V', 'V V small', 'even', lambda s, v, w, n: v)  # each step swaps the two, and the function that returns too
operation('V', 'K', 'names', lambda s, k: part(k['m'], 'names'))
operation('V', 'Q', 'arrof', lambda s, m: part(m, 'arr'))
operation('V', 'Q', 'namesof', lambda s, m: part(m, 'names'))
operation('V', 'NK', 'sof', lambda s, k: k['s'])
operation('V', 'NK', 'nof', lambda s, k: part(k['k']['m'], 'names'))
operation('V', 'KB', 'own', lambda s, k: s.own(k, 'arr'))
operation('V', 'KB flag', 'eith', lambda s, k, c: s.own(k, 'arr') if c else part(k['m'], 'arr'))
operation('V', 'B', 'ownb', lambda s, b: s.own(b, 'arr'))
operation('V', 'B', 'datb', lambda s, b: b['s'])
operation('V', 'RR', 'rrv', lambda s, r: part(r['r'], 'v'))
operation('V', 'KE', 'payk', lambda s, k: part(k['m'], 'b'))
operation('V', 'PY', 'ptx', lambda s, p: p['b'])
operation('Q', 'place', '{0}', lambda s, p: s.ref(p))
operation('Q', '=TW', '{0}.a', lambda s, t: t['a'])
operation('Q', '=TW', '{0}.b', lambda s, t: t['b'])
operation('Q', 'K', 'mref', lambda s, k: k['m'])
operation('Q', 'KB', 'mkb', lambda s, k: k['m'])
operation('Q', 'TW flag', 'mtw', lambda s, t, c: picked(t['a'], t['b'], c))
operation('Q', 'RR', 'rrm', lambda s, r: (('r', 'm'), r['r'][1]))
operation('Q', 'Q Q flag', 'choose', lambda s, a, b, c: picked(a, b, c))
operation('Q', '', 'rmof(r)', lambda s: (('r', 'm'), s.ref(('r',))[1]))
operation('K', 'place', 'K {{ m: ref {0} }}', lambda s, p: {'m': s.ref(p)})
operation('K', 'Q', 'kmk', lambda s, m: {'m': m})
operation('K', 'Q', '(try kerr({0}, 3))', lambda s, m: {'m': m})
operation('K', 'Q Q small', 'kodd', lambda s, a, b, n: {'m': swapped(a, b, n)})
operation('K', 'K', 'again', lambda s, k: {'m': k['m']})
operation('K', '=NK', '{0}.k', lambda s, k: k['k'])
operation('KB', 'place', 'KB {{ m: ref {0}, arr: [4]u8 {{ 5, 6, 7, 8 }}, n: 4 }}', lambda s, p: {'m': s.ref(p), 'arr': [5, 6, 7, 8], 'n': 4})
operation('KB', 'Q', 'kbmk({0}, 4)', lambda s, m: {'m': m, 'arr': [5, 6, 7, 8], 'n': 4})
operation('TW', 'place place', 'TW {{ a: ref {0}, b: ref {1} }}', lambda s, a, b: {'a': s.ref(a), 'b': s.ref(b)})
operation('TW', 'Q Q', 'twmk', lambda s, a, b: {'a': a, 'b': b})
operation('NK', 'Q V', 'nkmk', lambda s, m, v: {'k': {'m': m}, 's': v})
operation('NK', 'K =V', 'NK {{ k: {0}, s: {1}, n: 1 }}', lambda s, k, v: {'k': k, 's': v})
operation('RR', '', 'RR {{ r: ref r }}', lambda s: {'r': s.ref(('r',))})
operation('RR', '', 'rrmk(r)', lambda s: {'r': s.ref(('r',))})
operation('CN', 'place', 'CN {{ n: ref {0}.id }}', lambda s, p: {'at': s.now(*p, 'id')})
operation('CN', 'place', 'cn({0}.id)', lambda s, p: {'at': s.now(*p, 'id')})
operation('CN', 'Q', 'cid', lambda s, m: {'at': part(m, 'id')})
operation('CN', '=KB', 'CN {{ n: ref {0}.n }}', lambda s, k: {'at': s.own(k, 'n')})
operation('CN', 'KB', 'ckb', lambda s, k: {'at': s.own(k, 'n')})
operation('KE', '', 'kem(en)', lambda s: {'m': s.ref(('en',))})
operation('KE', '', 'KE {{ m: ref en, n: 1 }}', lambda s: {'m': s.ref(('en',))})
operation('PY', 'V', 'mkt', lambda s, a: {'a': a, 'b': a})
operation('PY', 'V V', 'mkd', lambda s, a, b: {'a': a, 'b': b})
operation('B', 'V', 'bmk', lambda s, v: {'s': v, 'arr': [1, 2, 3, 4], 'n': 0})
operation('B', '=V', 'B {{ s: {0}, arr: [4]u8 {{ 1, 2, 3, 4 }}, n: 0 }}', lambda s, v: {'s': v, 'arr': [1, 2, 3, 4], 'n': 0})
TYPES = ('V', 'Q', 'K', 'KB', 'TW', 'NK', 'RR', 'CN', 'KE', 'PY', 'B')
RECORDS = TYPES[2:]
MAKERS = {ty: [name for name, op in OPERATIONS.items() if op.result == ty] for ty in TYPES}
NAME = r'\b(?:' + '|'.join(ty.lower() for ty in TYPES) + r')\d+\b'


def text(expression):
    name, *arguments = expression
    if name == 'var': return arguments[0]
    op = OPERATIONS[name]
    return op.text.format(*(text(a) if kind in TYPES else placed(a) if kind == 'place' else str(a).lower() for kind, a in zip(op.kinds, arguments)))


def value(expression, state):
    name, *arguments = expression
    if name == 'var': return state.named(arguments[0])
    op = OPERATIONS[name]
    return op.value(state, *(value(a, state) if kind in TYPES else state.named(a) if kind[0] == '=' else a for kind, a in zip(op.kinds, arguments)))


# Writes: (function, place or the name of a B). Each returns 0.

def write_text(write):
    function, to = write
    return f'{function}(mut {placed(to) if isinstance(to, tuple) else to})'


def do_write(write, state):
    function, to = write
    if function == 'grow': state.write(to, state.bytes[to] + GROWN)
    elif function == 'poke': state.write(to, [99, *state.bytes[to][1:]])
    elif function == 'bump':
        state.write((*to, 'names'), state.bytes[(*to, 'names')] + GROWN)
        state.write((*to, 'arr'), [98, *state.bytes[(*to, 'arr')][1:]])
        state.write((*to, 'id'), state.bytes[(*to, 'id')] + 1)
    elif function == 'wipe': state.write(('en', 'b'), [])
    elif function == 'growl':
        places = [place for place in state.version if place[0] == 'l']
        for place in places: state.write(place, state.bytes[place])
        count = len({place[1] for place in places})
        for at in range(5): state.record(('l', count + at), 77)
    else:
        b = state.named(to)
        arr, n = (*b['home'], 'arr'), (*b['home'], 'n')
        if function == 'step':
            state.write(arr, [state.bytes[arr][0], state.read(b['s'])[0], *state.bytes[arr][2:]])
            state.write(n, state.bytes[n] + 1)
        else:  # cut
            state.write(('text',), [122, 122])
            b['s'] = state.now('text')
            state.write(arr, [9] * 4)
            state.write(n, 7)


# Calls that take a view and write: the text, the type of {0}, the write ({1} is its place, {2} its call) and what is shown.
def names_of(ref): return part(ref, 'names')


CALLS = {
    'put': ('put(mut {1}, {0})', 'V', 'grow', lambda v: v), 'tup': ('tup({0}, mut {1})', 'V', 'grow', lambda v: v),
    'puta': ('puta(mut {1}, {0})', 'V', 'poke', lambda v: v), 'tupm': ('tupm({0}, mut {1})', 'V', 'bump', lambda v: v),
    'putk': ('putk(mut {1}, {0})', 'K', 'bump', lambda k: part(k['m'], 'names')), 'tukm': ('tukm({0}, mut {1})', 'KB', 'bump', lambda k: part(k['m'], 'arr')),
    'shn': ('shn({0}, {2})', 'V', None, lambda v: v), 'shk': ('shk({0}, {2})', 'K', None, lambda k: part(k['m'], 'arr')),
    'shr': ('shr({0}, {2})', 'Q', None, names_of), 'index': ('print({0}[{2}])', 'V', None, lambda v: v),
}

# Statements: ('let', name, expression), ('show', expression, its type), ('write', write, number), ('assign', place),
# ('count', place), ('field', name, field), ('call', name, expression, write), ('copied', first, place, place, place),
# ('defer', expression), ('given', expression, write, number) and the blocks (form, header or None, body, number).
BLOCKS = {'for', 'loop', 'if', 'closure', 'arm', 'view arm', 'catch'}


def captures(body):
    """The list of a closure, from the text of its body."""
    declared = set(re.findall(r'(?:let|mut) (\w+) =', body)) | set(re.findall(r'Pay\.T\((\w+)\)', body))
    names = set(re.findall(rf'(?<![.\w])(?:m|r|l|en|i0|i1)\b(?!:)|{NAME}', body)) - declared
    def lent(name):
        if name in {'i0', 'i1'} or re.fullmatch(r'v\d+', name): return 'copy '
        return 'mut ' if re.search(rf'mut {name}\b(?! =)|(?m:^\s*{name}\b[^=(\n]*(?: = | \+= ))', body) else 'ref '
    return ', '.join(lent(name) + name for name in sorted(names))


def line(statement, pad='    ', captured=()):
    form, *a = statement
    def inside(body): return '\n'.join(line(s, pad + '    ', captured) for s in body)
    if form == 'let':
        kind = 'mut' if re.match(r'k?b\d', a[0]) else 'let'
        # A captured Q names the borrowed aggregate inside the closure.
        # Reborrow that place. A plain local alias still copies the reference.
        borrow = a[1][0] == "{0} place" or (a[1][0] == "var" and a[1][1] in captured)
        shown = f'{kind} {a[0]} = {"ref " if borrow else ""}{text(a[1])}'
    elif form == 'show': shown = {'V': 'show({})', 'Q': 'shr({}, 0)', 'CN': 'print({}.n)'}[a[1]].format(text(a[0]))
    elif form == 'write': shown = f'let z{a[1]} = {write_text(a[0])}'
    elif form == 'assign': shown = f'{placed(a[0])} = try {"mr" if a[0] == ("r",) else "mk"}(9)'
    elif form == 'count': shown = f'{placed(a[0])}.id += 1'
    elif form == 'field': shown = f'{a[0]}.n += 1' if a[1] == 'n' else f'{a[0]}.arr[0] = 55'
    elif form == 'call': shown = CALLS[a[0]][0].format(text(a[1]), placed(a[2][1]) if isinstance(a[2][1], tuple) else a[2][1], write_text(a[2]))
    elif form == 'copied':
        copy = f'P {{ x: {placed(a[2])}.id, y: {placed(a[3])}.arr[1] as u64 }}'
        shown = f'shp({copy}, mut {placed(a[1])})' if a[0] else f'shq(mut {placed(a[1])}, {copy})'
    elif form == 'defer': shown = f'defer show({text(a[0])})'
    elif form == 'given':
        write = write_text(a[1])
        shown = f'appk({text(a[0])}, fn [{captures(write)}](given{a[2]}) {{ let z = {write} return total(view(given{a[2]}.names)) }})'
    else:
        header, body, n = a
        if form == 'closure':
            bindings = captures(inside(body))
            captured = set(re.findall(r'\bq\d+\b', bindings))
        end = {'for': f'\n{pad}    print(x{n})\n{pad}    if x{n} == 0 {{ break }}\n{pad}}}', 'closure': f'\n{pad}}})', 'arm': f'\n{pad}}} }}',
               'view arm': f'\n{pad}}} Pay.E {{ print(0) }} }}', 'catch': f'\n{pad}    return\n{pad}}}'}.get(form, f'\n{pad}}}')
        head = {'for': lambda: f'for x{n} in {text(header)} {{', 'loop': lambda: f'for _i{n} in 0..2 {{', 'if': lambda: 'if m.id < 1000 {',
                'closure': lambda: f'each(1, fn [{bindings}](_i{n}) {{',
                'arm': lambda: f'match borrow en.e {{ En.A(x) {{ print(x) }} En.B(held{n}), En.C {{ x: _, b: held{n} }} {{\n{pad}    let v{n} = view(held{n})',
                'view arm': lambda: f'match {text(header)} {{ Pay.T(v{n}), Pay.D {{ a: v{n}, b: _ }} {{',
                'catch': lambda: f'let _c{n} = tried({text(header)}, 2000) catch |_e{n}| {{'}[form]()
        shown = f'{head}\n{inside(body)}{end}'
    return pad + shown


class Run:
    """The model of one program."""

    def __init__(self, program):
        self.state = Memory()
        try: self.block(program)
        except Left: pass

    def block(self, body, last=None):
        """A block of its own ends its names and its deferred calls; `last` is printed before these."""
        state, before, left, late = self.state, set(self.state.names), None, []
        try:
            for statement in body:
                self.step(statement, late)
                state.end_temporaries()
            if last is not None: state.output.append(last)
        except Left as left_:
            left = left_
            state.end_temporaries()
        for shown in reversed(late):
            state.show(value(shown, state))
            state.end_temporaries()
        for name in set(state.names) - before: del state.names[name]
        if left: raise left

    def step(self, statement, late):
        state, (form, *a) = self.state, statement
        if form == 'let':
            made = value(a[1], state)
            state.names[a[0]] = state.homed(state.copied(made), temporary=False) if isinstance(made, dict) else made
        elif form == 'show':
            shown = value(a[0], state)
            if a[1] == 'CN': state.output.append(str(state.read(shown['at'])))
            else: state.show(shown if a[1] == 'V' else names_of(shown))
            if a[1] == 'Q': state.output.append('0')
        elif form == 'write': do_write(a[0], state)
        elif form == 'assign': state.whole_r(9) if a[0] == ('r',) else state.record(a[0], 9)
        elif form == 'count': state.write((*a[0], 'id'), state.bytes[(*a[0], 'id')] + 1)
        elif form == 'field':
            place = (*state.named(a[0])['home'], a[1])
            held = state.bytes[place]
            state.write(place, held + 1 if a[1] == 'n' else [55, *held[1:]])
        elif form == 'call':
            _, _, write, shows = CALLS[a[0]]
            shown = shows(value(a[1], state))
            do_write(a[2], state)
            if a[0] == 'index': state.output.append(str(state.read(shown)[0]))
            else:
                state.show(shown)
                if write is None: state.output.append('0')
        elif form == 'copied':
            x, y = state.bytes[(*a[2], 'id')], state.bytes[(*a[3], 'arr')][1]
            do_write(('bump', a[1]), state)
            state.output.append(f'{x} {y}')
        elif form == 'defer': late.append(a[0])
        elif form == 'given':
            given = value(a[0], state)
            do_write(a[1], state)
            state.output.append(str(sum(state.read(names_of(given)))))
        else: self.enter(form, *a)

    def enter(self, form, header, body, n):
        state = self.state
        if form == 'for':
            view = value(header, state)
            if len(state.read(view)) > 8: raise Skip
            kept, state.temporary = state.temporary, []
            for at in range(len(state.read(view))):
                item = state.read(view)[at]
                self.block(body, str(item))
            state.read(view)
            state.temporary = kept
        elif form == 'loop':
            for _ in range(2): self.block(body)
        elif form == 'if': self.block(body)
        elif form == 'closure':
            try: self.block(body)
            except Left: pass
        elif form == 'catch':
            value(header, state)
            self.block(body)
            raise Left
        elif form == 'arm' and not state.bytes[('en', 'b')]: state.output.append('4')
        else:
            state.names[f'v{n}'] = state.now('en', 'b') if form == 'arm' else value(header, state)['a']
            self.block(body)
            state.names.pop(f'v{n}', None)


def judge(program):
    """('safe', output), ('unsafe', place) or ('skip', None)."""
    try: return 'safe', ''.join(printed + '\n' for printed in Run(program).state.output)
    except Stale as stale: return 'unsafe', stale.args[0]
    except (Skip, KeyError, IndexError): return 'skip', None


class Random:
    """Writes programs."""

    def __init__(self, seed):
        self.rng, self.named, self.count, self.scopes = random.Random(seed), False, 0, [{}]

    def number(self):
        self.count += 1
        return self.count

    def names(self, ty): return [name for scope in self.scopes for name, of in scope.items() if of == ty]

    def expression(self, ty, depth=2, inner=False):
        """An expression of a type; one of depth 0 has no expressions in it, where the type has such a form."""
        names = self.names(ty)
        if self.named and inner and ty in RECORDS:
            if not names: raise Skip
            return 'var', self.rng.choice(names)
        makers = [name for name in MAKERS[ty] if self.possible(name)]
        if depth <= 0: makers = [name for name in makers if not set(OPERATIONS[name].kinds) & set(TYPES)] or makers
        chosen = self.rng.choice(makers + ['var'] * (len(names) and 2 + len(makers) // 6))
        return ('var', self.rng.choice(names)) if chosen == 'var' else self.applied(chosen, depth)

    def possible(self, name): return all(self.names(kind[1:]) for kind in OPERATIONS[name].kinds if kind[0] == '=')

    def applied(self, name, depth, given=None):
        """The operation with random arguments, and with the expression `given` at the place of that number."""
        arguments = []
        for i, kind in enumerate(OPERATIONS[name].kinds):
            if given and i == given[0]: arguments.append(given[1][1] if kind[0] == '=' else given[1])
            elif kind in TYPES: arguments.append(self.expression(kind, depth - 1, inner=True))
            elif kind[0] == '=': arguments.append(self.rng.choice(self.names(kind[1:])))
            else: arguments.append({'place': self.place, 'flag': lambda: self.rng.random() < 0.5, 'small': lambda: self.rng.randrange(4)}[kind]())
        return name, *arguments

    def place(self): return self.rng.choice(PLACES)

    def write(self, function=None):
        bs = self.names('B')
        function = function or self.rng.choice(['grow', 'grow', 'poke', 'bump', 'growl', 'wipe', *['step', 'cut'] * (len(bs) and 2)])
        if function in {'step', 'cut'}: return function, self.rng.choice(bs)
        to = {'growl': ('l',), 'wipe': ('en',), 'bump': self.place(), 'poke': (*self.place(), 'arr'),
              'grow': self.rng.choice([*((*place, 'names') for place in PLACES), ('r', 'v')])}[function]
        return function, to

    def let(self, named=True):
        """A variable. Where it reaches into a record, that one is a name too: a temporary one ends with the statement (E171)."""
        self.named = named
        while True:
            ty = self.rng.choice(['V', 'V', 'V', 'Q', 'KB', *TYPES, 'B'])
            try: made = self.expression(ty)
            except Skip: continue
            break
        self.named = False
        name = f'{ty.lower()}{self.number()}'
        self.scopes[-1][name] = ty
        return ('let', name, made), ty

    def changed(self):
        """A write as a statement."""
        what, held = self.rng.random(), self.names('KB')
        if what < 0.55: return 'write', self.write(), self.number()
        if what < 0.75: return 'assign', self.rng.choice([*PLACES[:3], ('r',)])
        if what < 0.88 or not held: return 'count', self.place()
        return 'field', self.rng.choice(held), self.rng.choice(['n', 'arr'])

    def statement(self, depth=2):
        rng, what = self.rng, self.rng.random()
        if what < 0.30: return self.let(named=rng.random() < 0.9)[0]
        if what < 0.52: return self.changed()
        if what < 0.63: return 'show', self.expression('V'), 'V'
        if what < 0.66: return 'show', self.expression('Q'), 'Q'
        if what < 0.70 and self.names('CN'): return 'show', ('var', rng.choice(self.names('CN'))), 'CN'
        if what < 0.84:
            if rng.random() < 0.15: return 'copied', rng.random() < 0.5, self.place(), self.place(), self.place()
            name = rng.choice(list(CALLS))
            return 'call', name, self.expression(CALLS[name][1]), self.write(CALLS[name][2])
        if depth <= 0: return 'show', self.expression('V'), 'V'
        n, form = self.number(), rng.choice(['for', 'for', 'loop', 'if', 'closure', 'closure', 'given', 'arm', 'view arm', 'defer', 'catch'])
        if form == 'defer':
            shown = self.expression('V')
            return ('show', shown, 'V') if 'try ' in text(shown) else (form, shown)  # a deferred call handles its errors (E150)
        if form == 'given': return form, self.expression('Q'), self.write(), n
        header = self.expression('PY' if form == 'view arm' else 'V') if form in {'for', 'view arm', 'catch'} else None
        self.scopes.append({f'v{n}': 'V'} if form in {'arm', 'view arm'} else {})
        body = [self.statement(depth - 1) for _ in range(rng.randint(1, 3))]
        self.scopes.pop()
        return self.closed((form, header, body, n))

    @staticmethod
    def closed(block):
        """The block; a closure whose body has `try` is a branch, since an error does not leave a closure."""
        return ('if', *block[1:]) if block[0] == 'closure' and 'try ' in line(block) else block

    def program(self): return [self.statement() for _ in range(self.rng.randint(4, 9))]

    def read(self, name, ty):
        """A statement that reads through the variable."""
        if ty == 'CN': return 'show', ('var', name), 'CN'
        shown = 'var', name
        while ty not in {'V', 'Q'} or self.rng.random() < 0.3:
            takes = {ty, '=' + ty} if shown[0] == 'var' else {ty}
            maker, at = self.rng.choice([(maker, at) for maker, op in OPERATIONS.items() if op.result != 'CN' and self.possible(maker)
                                         for at, kind in enumerate(op.kinds) if kind in takes])
            shown, ty = self.applied(maker, 1, (at, shown)), OPERATIONS[maker].result
        return 'show', shown, ty

    def directed(self):
        """Makes values, then writes what the last one shows, and reads it: always unsafe. None where no write reaches it."""
        rng, program = self.rng, [self.let()[0] for _ in range(self.rng.randint(1, 4))]
        made, ty = self.let()
        name = made[1]
        program.append(made)
        if rng.random() < 0.4:  # through a value that is made of it
            for _ in range(12):
                derived, its = self.let()
                if repr(name) in repr(derived[2]):
                    program.append(derived)
                    name, ty = derived[1], its
                    break
        read = self.read(name, ty)
        writes = [write for write in (self.changed() for _ in range(25))
                  if judge([*program, write, read])[0] == 'unsafe' and judge([*program, write])[0] == 'safe']
        if not writes: return None
        write, n, form = rng.choice(writes), self.number(), rng.random()
        if form < 0.35: return [*program, write, read]
        if form < 0.50: return [*program, self.closed(('closure', None, [write], n)), read]
        if form < 0.55: return [*program, self.closed(('closure', None, [write, read], n))]
        if form < 0.65: return [*program, (rng.choice(['arm', 'if']), None, [write], n), read]
        if form < 0.70: return [*program, ('view arm', self.expression('PY', 1), [write], n), read]
        if form < 0.80: return [*program, ('loop', None, [read, write], n)]
        if form < 0.90 and ty == 'V': return [*program, ('for', ('var', name), [write], n)]
        if write[0] == 'write' and read[2] == 'V': return [*program, ('call', 'shn', read[1], write[1])]
        return [*program, ('defer', read[1]), write] if read[2] == 'V' and 'try ' not in text(read[1]) else [*program, write, read]


# A smaller program: without a statement, a block without its frame, a part of an expression for the whole.

def smaller(body):
    for i, statement in enumerate(body):
        yield body[:i] + body[i + 1:]
        if statement[0] in BLOCKS:
            yield body[:i] + statement[2] + body[i + 1:]
            for inner in smaller(statement[2]): yield [*body[:i], (*statement[:2], inner, statement[3]), *body[i + 1:]]
        for j, item in enumerate(statement):
            if isinstance(item, tuple) and item[0] in OPERATIONS:
                for simpler in parts(item): yield [*body[:i], (*statement[:j], simpler, *statement[j + 1:]), *body[i + 1:]]


def parts(expression):
    if expression[0] == 'var': return
    op = OPERATIONS[expression[0]]
    for i, (kind, argument) in enumerate(zip(op.kinds, expression[1:]), 1):
        if kind == op.result: yield argument
        if kind == '=' + op.result: yield 'var', argument
        if kind in TYPES:
            for simpler in parts(argument): yield *expression[:i], simpler, *expression[i + 1:]


def case(program, borrowed):
    """The function, with the owners as its own variables or as `mut` parameters."""
    verdict, output = judge(program)
    if any(statement in repr(program) for statement in ("('assign', ('m',))", "('assign', ('r',))")): borrowed = False  # of a parameter: E160
    owners, index = 'mut m = try mk(1) mut r = try mr(21) mut l = try ml(51) mut en = try me()', '    let i0: usize = 0 let i1: usize = 1'
    head = f'fn NAME() -> Error!void {{\n    {owners}\n'
    if borrowed: head += '    try NAME_(mut m, mut r, mut l, mut en)\n}\nfn NAME_(m: mut M, r: mut R, l: mut Buffer(M), en: mut ME) -> Error!void {\n'
    body = '\n'.join(line(statement) for statement in program)
    return batches.Case(f'{head}{index}\n{body}\n}}\n', output if verdict == 'safe' else None, (program, borrowed))


def shrink(found, keep):
    program, borrowed = found.program
    found = batches.Case(found.text, found.output, program)
    return batches.reduced(found, smaller, judge, lambda candidate: case(candidate, borrowed), keep)


def cases_of(seed):
    programs = [Random(f'{seed}/{i}').program() for i in range(RANDOM)]
    programs += [Random(f'{seed}/directed/{i}').directed() for i in range(DIRECTED)]
    rng = random.Random(seed)
    return [case(program, rng.random() < 0.33) for program in programs if program and judge(program)[0] != 'skip']


if __name__ == '__main__':
    raise SystemExit(batches.main(cases_of, PRELUDE, __doc__, shrink))
