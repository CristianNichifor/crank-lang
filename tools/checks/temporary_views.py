#!/usr/bin/env python3
"""Random programs that reach a view through a temporary value while another part of the expression writes.

    python3 tools/checks/temporary_views.py --seeds 0:20
    python3 tools/checks/temporary_views.py --seed 7

`str_of(cur(view(d.text)))` makes a record of a view, passes it by reference and gives the view back. The record is
gone at once, but the view still shows d. WAYS are such paths: through records, enums, generic records, arrays,
errors with `try` and `catch`, traits, `dyn`, closures, recursion and fields; a program goes through up to four of
them. USES hold the view while an operand beside it grows a buffer: that of d, which leaves the view stale and must
be refused, or that of o, which must print what the model says on every backend.

The first seeds go through every way with every use; the later ones choose.
"""
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import batches  # noqa: E402

CASES = 24  # of a seed
PRELUDE = '''import "base:mem"
error Error { include mem.Error, include mem.ArenaError, No, Bad { at: u32 } }
type Doc { text: Buffer(u8), arr: [4]u8 }
type Cur { s: []u8, n: u64 }
type Two { a: []u8, b: []u8 }
type Nest { c: Cur, d: Cur, n: u64 }
type Own { s: []u8, arr: [4]u8 }
type Gen(comptime T: Type) { s: []T, n: u64 }
enum Pay { Text([]u8), Both { a: []u8, b: []u8 }, Rec(Cur), None }
enum Opt(comptime T: Type) { Some(T), None }
fn cur(s: []u8) -> Cur { return Cur { s, n: 1 } }
fn curd(d: ref Doc) -> Cur { let q = view(d.text) return Cur { s: q, n: 1 } }
fn two(a: []u8, b: []u8) -> Two { return Two { a, b } }
fn nest(a: []u8, b: []u8) -> Nest { return Nest { c: cur(a), d: cur(b), n: 2 } }
fn own(s: []u8) -> Own { return Own { s, arr: [4]u8 { 1, 2, 3, 4 } } }
fn gen(comptime T: Type, s: []T) -> Gen(T) { return Gen(T) { s, n: 1 } }
fn gens(comptime T: Type, g: ref Gen(T)) -> []T { return g.s }
fn tcur(s: []u8, n: u64) -> Error!Cur { if n == 0 { fail Error.No } return Cur { s, n } }
fn tstr(c: ref Cur, n: u64) -> Error![]u8 { if n == 0 { fail Error.Bad { at: 3 } } return c.s }
fn str_of(c: ref Cur) -> []u8 { return c.s }
fn stv(c: Cur) -> []u8 { return c.s }
fn fa(t: ref Two) -> []u8 { return t.a }
fn fb(t: ref Two) -> []u8 { return t.b }
fn eit(t: ref Two, k: u64) -> []u8 { if k == 0 { return t.a } return t.b }
fn nc(n: ref Nest) -> Cur { return n.c }
fn nd(n: ref Nest) -> []u8 { return n.d.s }
fn owns(o: ref Own) -> []u8 { return o.s }
fn owna(o: ref Own) -> []u8 { return o.arr[0..] }
fn again(c: ref Cur) -> Cur { let s = c.s return Cur { s, n: c.n } }
fn id(s: []u8) -> []u8 { return s }
fn pay(s: []u8) -> Pay { return Pay.Text(s) }
fn payb(a: []u8, b: []u8) -> Pay { return Pay.Both { a, b } }
fn payr(a: []u8) -> Pay { return Pay.Rec(cur(a)) }
fn ptext(p: ref Pay) -> []u8 { match borrow p { Pay.Text(s) { return s } Pay.Both { a: _, b } { return b } Pay.Rec(c) { return c.s } Pay.None { return "none" } } }
fn ptextv(p: Pay) -> []u8 { match p { Pay.Text(s) { return s } Pay.Both { a: _, b } { return b } Pay.Rec(c) { return c.s } Pay.None { return "none" } } }
fn opt(s: []u8) -> Opt([]u8) { return Opt.Some(s) }
fn unw(o: ref Opt([]u8)) -> []u8 { match borrow o { Opt.Some(s) { return s } Opt.None { return "none" } } }
fn unwv(o: Opt([]u8)) -> []u8 { match o { Opt.Some(s) { return s } Opt.None { return "none" } } }
trait Tx { fn tx(self: ref Self) -> []u8 }
impl Tx for Cur { fn tx(self: ref Self) -> []u8 { return self.s } }
trait Ag { fn ag(self: ref Self) -> Cur }
impl Ag for Cur { fn ag(self: ref Self) -> Cur { let s = self.s return Cur { s, n: 2 } } }
trait Dt { fn dt(self: ref Self) -> []u8 }
impl Dt for Doc { fn dt(self: ref Self) -> []u8 { return view(self.text) } }
fn dtx(x: ref dyn Dt) -> []u8 { return Dt.dt(x) }
fn even(c: ref Cur, n: u64) -> []u8 { if n == 0 { return c.s } return odd(c, n - 1) }
fn odd(c: ref Cur, n: u64) -> []u8 { if n == 0 { return c.s } return even(c, n - 1) }
fn call0(f: ref fn() -> []u8) -> []u8 { return f() }
fn grow(d: mut Doc) -> usize { for _ in 0..40 { buffer.push(mut d.text, 200) catch return 0 } return 0 }
fn show(v: []u8, n: usize) { print(v[0], v.len, n) }
fn showc(v: Cur, n: usize) { print(v.s[0], v.s.len, n) }
fn showr(v: ref Cur, n: usize) { print(v.s[0], v.s.len, n) }
fn showt(t: Two, n: usize) { print(t.a[0], t.b[0], n) }
fn len_of(v: []u8, w: []u8, n: usize) -> usize { return v.len + w.len + n }
fn doc(i: u8) -> Error!Doc { mut h = system_allocator() return Doc { text: try buffer.fill(mut h, 3, i), arr: [4]u8 { i, i, i, i } } }
'''
# A path to the bytes {0}; {1} are the bytes of a third value.
WAYS = {
    'record': 'str_of(cur({0}))', 'by value': 'stv(cur({0}))', 'again': 'str_of(again(cur({0})))', 'again twice': 'str_of(again(again(cur({0}))))',
    'first of two': 'fa(two({0}, {1}))', 'second of two': 'fb(two({1}, {0}))', 'either': 'eit(two({1}, {0}), 1)',
    'nested': 'str_of(nc(nest({0}, {1})))', 'nested second': 'nd(nest({1}, {0}))', 'beside an array': 'owns(own({0}))', 'generic': 'gens(u8, gen(u8, {0}))',
    'try': 'str_of(try tcur({0}, 1))', 'try of a view': '(try tstr(cur({0}), 1))', 'try twice': '(try tstr(try tcur({0}, 1), 1))',
    'catch': '(tstr(cur({0}), 1) catch "zz")', 'caught': '(tstr(cur({1}), 0) catch {0})', 'caught record': '(tstr(cur({1}), 0) catch str_of(cur({0})))',
    'enum': 'ptext(pay({0}))', 'variant': 'ptext(Pay.Text({0}))', 'enum with fields': 'ptext(payb({1}, {0}))',
    'variant with fields': 'ptext(Pay.Both {{ a: {1}, b: {0} }})', 'enum of a record': 'ptext(payr({0}))', 'variant of a record': 'ptext(Pay.Rec(cur({0})))',
    'enum by value': 'ptextv(payb({1}, {0}))', 'variant by value': 'ptextv(Pay.Both {{ a: {1}, b: {0} }})',
    'generic enum': 'unw(opt({0}))', 'generic variant': 'unw(Opt.Some({0}))', 'generic enum by value': 'unwv(opt({0}))',
    'trait': 'Tx.tx(cur({0}))', 'trait with a record': 'Tx.tx(Ag.ag(cur({0})))', 'trait twice': 'Tx.tx(Ag.ag(Ag.ag(cur({0}))))',
    'recursion': 'even(cur({0}), 3)', 'identity': 'id({0})', 'field': 'cur({0}).s', 'nested field': 'nest({1}, {0}).d.s',
    'field as an argument': 'str_of(nest({0}, {1}).c)', 'field of a result': 'nc(nest({0}, {1})).s', 'field after try': '(try tcur({0}, 1)).s',
    'literal': 'str_of(Cur {{ s: {0}, n: 1 }})', 'literal of two': 'fb(Two {{ a: {1}, b: {0} }})',
}
NAMED = {'literal', 'literal of two', 'variant with fields', 'variant by value'}  # a field of a literal takes the name of a view (E714)
# Where a path starts: the text, its first byte and its length.
STARTS = {'text': ('view(d.text)', 1, 3), 'array': ('d.arr[0..]', 1, 4), 'record of d': ('str_of(curd(d))', 1, 3), 'dyn': ('dtx(dyn(Dt, ref d))', 1, 3),
          'closure': ('call0(fn [ref d]() {{ return view(d.text) }})', 1, 3), 'variable': ('q', 1, 3), 'text literal': ('id("lit")', 108, 3)}
# The bytes {0} are held while {1} grows; what this prints for the first byte a and the length n. None: it holds no
# address when the write comes, so the program is safe either way.
USES = {
    'later argument': ('show({0}, grow(mut {1}))', '{a} {n} 0'), 'two arguments': ('print(len_of({0}, {0}, grow(mut {1})))', '{twice}'),
    'for': ('for x in {0} {{ print(x, grow(mut {1})) if x > 0 {{ break }} }}', '{a} 0'), 'index': ('print({0}[grow(mut {1})])', '{a}'),
    'record': ('showc(cur({0}), grow(mut {1}))', '{a} {n} 0'), 'record by reference': ('showr(cur({0}), grow(mut {1}))', '{a} {n} 0'),
    'record of two': ('showt(two({0}, "x"), grow(mut {1}))', '{a} 120 0'), 'let': ('let v = id({0}) let z = grow(mut {1}) print(v[0], v.len, z)', '{a} {n} 0'),
    'match': ('match pay({0}) {{ Pay.Text(s) {{ let z = grow(mut {1}) print(s[0], z) }} _ {{ print(2) }} }}', '{a} 0'),
    'closure with an environment': ('mut h = system_allocator() mut ar = try arena(mut h, 4096) '
                                    'let f = try closure_in(mut ar, fn [](a: []u8, n: usize) -> usize {{ return a[0] as usize + n }}) print(f({0}, grow(mut {1})))', '{a}'),
}


def case(start, ways, use, stale):
    """One function; `ways` go from the bytes outwards."""
    text, first, length = STARTS[start]
    text, names = text.format(), 'let q = view(d.text) ' if start == 'variable' else ''
    for at, way in enumerate(ways):
        other = 'view(k.text)'
        if way in NAMED:
            names += f'let a{at}: []u8 = {text} let b{at} = {other} '
            text, other = f'a{at}', f'b{at}'
        text = WAYS[way].format(text, other)
    body, printed = USES[use]
    body = body.format(text, 'd' if stale else 'o')
    unsafe = stale and start not in {'text literal', 'array'}  # the array does not move
    if unsafe: body = body.replace('if x > 0 { break } ', '')  # the write must come before a second read
    output = None if unsafe else printed.format(a=first, n=length, twice=2 * length) + '\n'
    return batches.Case(f'fn NAME() -> Error!void {{ mut d = try doc(1) mut o = try doc(2) let k = try doc(3) {names}{body} }}\n', output, (start, ways, use, stale))


def cases_of(seed):
    table = [(way, use, stale) for way in WAYS for use in USES for stale in (True, False)]
    if seed * CASES < len(table): return [case('text', [way], use, stale) for way, use, stale in table[seed * CASES:(seed + 1) * CASES]]
    rng = random.Random(seed)
    return [case(rng.choice(list(STARTS)), rng.choices(list(WAYS), k=rng.randint(0, 4)), rng.choice(list(USES)), rng.random() < 0.5) for _ in range(CASES)]


def shrink(found, keep):
    """Leaves out ways while the finding stays."""
    start, ways, use, stale = found.program
    at = 0
    while at < len(ways):
        smaller = case(start, ways[:at] + ways[at + 1:], use, stale)
        if keep(smaller): found, ways = smaller, ways[:at] + ways[at + 1:]
        else: at += 1
    return found


if __name__ == '__main__':
    raise SystemExit(batches.main(cases_of, PRELUDE, __doc__, shrink))
