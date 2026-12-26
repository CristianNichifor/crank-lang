#!/usr/bin/env python3
"""Random programs about the end of large records and enums, compared with a Python model.

    python3 tools/checks/record_programs.py --seeds 0:60
    python3 tools/checks/record_programs.py --seed 7 --show

A record holds buffers, fixed arrays of owners, buffers of buffers, slabs, options, enums, other
records, values with a Cleanup impl and references to values outside it, so many that its
destruction has a number of steps about one of the limits of crank_lang/backends/shared/backend_cleanup.py.
A function makes one, reads it for the last time before its end, and allocates again: what a second
release of the old owners would free or overwrite is then in use. The value may be replaced, given
away, made in a loop or taken out of an enum by an arm that two variants share. Each allocation and
each step between them is a point that fails once, with an error that carries data, also halfway
through a record; what was made until then ends in the reverse order. Every byte that was written
is read back, also behind the references, beside the number of live allocations. The model follows
"Destruction order" and "Reference fields" of SPEC.md.
"""
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.backends.shared.backend_cleanup import LONG, VERY_LONG  # noqa: E402
from tools.checks import number_programs  # noqa: E402

RECORDS, WAYS = 3, 4
PRELUDE = '''import "base:cleanup"
import "base:mem"
import "core:option"
error Low { Spent { at: i32, odd: bool } = "spent", include mem.Error }
error Error { include Low, include mem.SlabError, Stopped { at: i64 } }
type Pair { left: Buffer(u8), right: Buffer(u8) }
type Inner { few: [2]Buffer(u8), one: Buffer(u8) }
type Loud { id: i32, data: Buffer(u8) }
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Self) { print("drop", self.id, self.data[0]) } }
enum Choice { Few([2]Buffer(u8)), Two { a: Buffer(u8), b: Buffer(u8) }, Number(i64), None }
fn own(n: i32, p: mut i32) -> Low!Buffer(u8) {
    p -= 1
    if p == 0 { fail Low.Spent { at: n, odd: n % 2 == 1 } }
    mut heap = system_allocator()
    mut made = try buffer.reserve(u8, mut heap, 8)
    try buffer.push(mut made, (n % 251) as u8)
    try buffer.push(mut made, (n % 13) as u8)
    return move made
}
fn pass(n: i32, p: mut i32) -> Error!void {
    p -= 1
    if p == 0 { fail Error.Stopped { at: n as i64 * 4294967297 } }
}
fn see(v: ref Buffer(u8)) -> i64 { return v[0] as i64 * 100 + v[1] as i64 }
fn loud(n: i32, p: mut i32) -> Low!Loud { return Loud { id: n, data: try own(n, mut p) } }
fn nested(n: i32, p: mut i32) -> Low!Buffer(Buffer(u8)) {
    mut heap = system_allocator()
    mut made = try buffer.reserve(Buffer(u8), mut heap, 2)
    try buffer.push(mut made, try own(n, mut p))
    try buffer.push(mut made, try own(n + 1, mut p))
    return move made
}
fn rows(n: i32) -> Error!Slab(i32) {
    mut heap = system_allocator()
    mut made = try slab_reserve(i32, mut heap, 3)
    for i in 0..n % 3 + 1 { let _id = try slab_push(mut made, i) }
    return move made
}
fn maybe(n: i32, p: mut i32) -> Low!option.Option(Buffer(u8)) {
    if n % 3 == 0 { return option.Option(Buffer(u8)).None }
    return option.Option(Buffer(u8)).Some(try own(n, mut p))
}
fn see_maybe(v: ref option.Option(Buffer(u8))) -> i64 {
    match borrow v {
        option.Option(Buffer(u8)).Some(data) { return see(data) }
        option.Option(Buffer(u8)).None { return -1 }
    }
}
fn choice(n: i32, p: mut i32) -> Low!Choice {
    if n % 4 == 0 { return Choice.Few([2]Buffer(u8) { try own(n, mut p), try own(n + 1, mut p) }) }
    if n % 4 == 1 { return Choice.Two { a: try own(n, mut p), b: try own(n + 1, mut p) } }
    if n % 4 == 2 { return Choice.Number(n as i64) }
    return Choice.None
}
fn see_choice(v: ref Choice) -> i64 {
    match borrow v {
        Choice.Few(few) { return see(few[0]) + see(few[1]) }
        Choice.Two { a, b } { return see(a) + see(b) }
        Choice.Number(n) { return n }
        Choice.None { return -1 }
    }
}
fn failed(e: Error) {
    match e {
        Error.Spent { at, odd } { print("spent", at, odd, live_allocations()) }
        Error.Stopped { at } { print("stopped", at, live_allocations()) }
        _ { print(error_name(e)) }
    }
}
'''


def see(n): return n % 251 * 100 + n % 13


class Failed(Exception): pass


class World:
    """What a run of the program has left to spend, holds and prints."""
    def __init__(self, points): self.points, self.live, self.out = points, 0, []

    def spend(self): self.points -= 1

    def own(self, n):
        self.spend()
        if not self.points: raise Failed(f'spent {n} {"true" if n % 2 else "false"}')
        self.live += 1

    def passed(self, n):
        self.spend()
        if not self.points: raise Failed(f'stopped {n * 4294967297}')

    def make(self, parts):
        """Make these (make, end) in order; where one fails, what was made ends in reverse."""
        done = []
        try:
            for make, end in parts:
                make()
                done.append(end)
        except Failed:
            for end in reversed(done): end()
            raise


class Kind:
    """A type of field: the steps of its end, how it is made and read, the numbers of its buffers, and what the number n shows."""
    def __init__(self, ty, steps, made, read, buffers, shown, extra=0, loud=False):
        self.ty, self.steps, self.made, self.read, self.buffers, self.shown = ty, steps, made, read, buffers, shown
        self.extra, self.loud = extra, loud  # allocations beside the buffers; whether each buffer is of a Loud

    def make(self, world, n):
        world.live += self.extra
        try: world.make([(lambda i=i: world.own(i), lambda i=i: self.drop(world, i)) for i in self.buffers(n)])
        except Failed:
            world.live -= self.extra
            raise

    def drop(self, world, i):
        if self.loud: world.out.append(f'drop {i} {i % 251}')
        world.live -= 1

    def end(self, world, n):
        for i in self.buffers(n): self.drop(world, i)  # the elements of an array end in ascending order
        world.live -= self.extra


def count(k): return lambda n: range(n, n + k)


def pair(n): return see(n) + see(n + 1)


def chosen(n): return (pair(n), pair(n), n, -1)[n % 4]


def few(n): return range(n, n + 2 if n % 4 < 2 else n)


def owned(*numbers): return ', '.join(f'try own({{n}} + {i}, mut p)' for i in numbers)


BUFFER = Kind('Buffer(u8)', 4, 'try own({n}, mut p)', 'see({x})', count(1), see)
KINDS = [
    Kind('[2]Buffer(u8)', 6, f'[2]Buffer(u8) {{{{ {owned(0, 1)} }}}}', 'see({x}[0]) + see({x}[1])', count(2), pair),
    Kind('[3]Pair', 12, '[3]Pair {{ ' + ', '.join(f'Pair {{{{ left: {owned(2 * i)}, right: {owned(2 * i + 1)} }}}}' for i in range(3)) + ' }}',
         ' + '.join(f'see({{x}}[{i}].{side})' for i in range(3) for side in ('left', 'right')), count(6), lambda n: sum(see(n + i) for i in range(6))),
    Kind('Inner', 12, f'Inner {{{{ few: [2]Buffer(u8) {{{{ {owned(0, 1)} }}}}, one: {owned(2)} }}}}', 'see({x}.few[0]) + see({x}.few[1]) + see({x}.one)',
         count(3), lambda n: pair(n) + see(n + 2)),
    Kind('Buffer(Buffer(u8))', 8, 'try nested({n}, mut p)', 'see({x}[0]) + see({x}[1])', count(2), pair, extra=1),
    Kind('Slab(i32)', 4, 'try rows({n})', '{x}.len as i64', count(0), lambda n: n % 3 + 1, extra=1),
    Kind('option.Option(Buffer(u8))', 8, 'try maybe({n}, mut p)', 'see_maybe({x})', lambda n: range(n, n + (n % 3 != 0)), lambda n: see(n) if n % 3 else -1),
    Kind('Choice', 20, 'try choice({n}, mut p)', 'see_choice({x})', few, chosen),
    Kind('[2]Choice', 22, '[2]Choice {{ try choice({n}, mut p), try choice({n} + 1, mut p) }}', 'see_choice({x}[0]) + see_choice({x}[1])',
         lambda n: [*few(n), *few(n + 1)], lambda n: chosen(n) + chosen(n + 1)),
]
LOUD = [
    Kind('Loud', 8, 'try loud({n}, mut p)', 'see({x}.data)', count(1), see, loud=True),
    Kind('[2]Loud', 10, '[2]Loud {{ try loud({n}, mut p), try loud({n} + 1, mut p) }}', 'see({x}[0].data) + see({x}[1].data)', count(2), pair, loud=True),
]
REFERENCES = (('Loud', 'far', 'see({x}.data)', 700), ('Buffer(u8)', 'near', 'see({x})', 800))  # type, what it refers to, how it is read, its number


class Record:
    def __init__(self, rng, index):
        self.name = f'R{index}'
        wanted = rng.choice((LONG, VERY_LONG)) + rng.choice((-6, -2, 0, 0, 2, 6))
        kinds, steps = [KINDS[0]], KINDS[0].steps  # always a fixed array: its elements are not zero after an ordinary drop
        others = KINDS + LOUD if rng.random() < .5 else KINDS
        while steps < wanted:
            kind = rng.choice(others) if rng.random() < .3 else BUFFER
            if kind.steps > wanted - steps + 2: kind = BUFFER
            kinds.append(kind)
            steps += kind.steps
        rng.shuffle(kinds)
        self.fields = [(f'f{i}', kind, 7 * i) for i, kind in enumerate(kinds)]
        self.order = rng.sample(self.fields, len(self.fields))  # as the literal makes them
        self.own = rng.random() < .2  # a Cleanup impl of the record: such a value is forgotten where it ends
        self.refs = [(f'r{i}', *rng.choice(REFERENCES)) for i in range(rng.randint(1, 3))] if rng.random() < .5 else []
        self.given = ', far, near' if self.refs else ''

    def declare(self):
        fields = [f'{f}: {kind.ty}' for f, kind, _ in self.fields]
        for i, (f, ty, *_) in enumerate(self.refs): fields.insert(i * 2, f'{f}: ref {ty}')
        name = self.name
        lines = [f'type {name} {{ id: i32, {", ".join(fields)} }}']
        seen = [read.format(x=f'self.{f}') for f, _, _, read, _ in self.refs]
        if self.own: lines.append(f'impl cleanup.Cleanup for {name} {{ fn cleanup(self: mut Self) {{ print({", ".join(["\"end\"", "self.id", *seen])}) }} }}')
        made = [f'{f}: {kind.made.format(n=f"(n + {at})")}' for f, kind, at in self.order]
        for i, (f, _, place, *_) in enumerate(self.refs): made.insert(i * 3, f'{f}: ref {place}')
        read = [f'({kind.read.format(x="v." + f)}) * {i + 1}' for i, (f, kind, _) in enumerate(self.fields)]
        read += [f'{how.format(x="v." + f)} * 3' for f, _, _, how, _ in self.refs]
        places = ', far: ref Loud, near: ref Buffer(u8)' if self.refs else ''
        lines += [f'fn make{name}(n: i32, p: mut i32{places}) -> Error!{name} {{ return {name} {{ id: n, {", ".join(made)} }} }}',
                  f'fn read{name}(v: ref {name}) -> i64 {{ return {" + ".join(read)} }}', f'fn give{name}(v: {name}) {{ print("given", v.id) }}']
        if not self.refs:
            lines += [f'enum E{name} {{ One {{ v: {name}, spare: Loud }}, Two {{ more: Buffer(u8), spare: Loud, n: i64, v: {name} }}, Number(i64) }}',
                      f'fn makeE{name}(n: i32, p: mut i32) -> Error!E{name} {{', f'    if n % 3 == 0 {{ return E{name}.Number(n as i64) }}',
                      f'    if n % 3 == 1 {{ return E{name}.One {{ v: try make{name}(n, mut p), spare: try loud(n + 500, mut p) }} }}',
                      f'    return E{name}.Two {{ more: try own(n + 501, mut p), spare: try loud(n + 500, mut p), n: 5, v: try make{name}(n, mut p) }}', '}']
        return '\n'.join(lines)

    def read(self, n): return sum(kind.shown(n + at) * (i + 1) for i, (_, kind, at) in enumerate(self.fields)) + sum(see(at) * 3 for *_, at in self.refs)

    def make(self, world, n):
        world.make([(lambda k=kind, m=n + at: k.make(world, m), lambda k=kind, m=n + at: k.end(world, m)) for _, kind, at in self.order])

    def end(self, world, n):
        if self.own: world.out.append(' '.join(map(str, ['end', n, *(see(at) for *_, at in self.refs)])))
        for _, kind, at in reversed(self.fields): kind.end(world, n + at)


class Scope:
    """The owners of a function; those that are left end in reverse, also when a point fails."""
    def __init__(self): self.owners = []

    def __enter__(self): return self

    def __exit__(self, *_):
        for end in reversed(self.owners): end()

    def add(self, end):
        self.owners.append(end)
        return end

    def drop(self, end):
        self.owners.remove(end)
        end()


class Way:
    """A function that ends a value of the record before it allocates again, and returns the new buffers."""
    def __init__(self, rng, record, index):
        self.record, self.name = record, f'go{record.name}_{index}'
        self.form = rng.choice(('made', 'made', 'taken', 'loop', 'given', *(() if record.refs else ('replaced', 'matched', 'matched'))))
        self.count = rng.choice((2, 5, 12))
        self.spare = rng.random() < .5  # whether the arm names the other owner of both variants

    def text(self):
        r, form, refs = self.record.name, self.form, self.record.given
        body = [] if form in {'taken', 'matched'} else [f'{"mut" if form == "replaced" else "let"} v = try make{r}(n, mut p{refs})']
        body += [f'print("first", read{r}(v), live_allocations())', 'try pass(n, mut p)']
        if form == 'replaced': body.append(f'v = try make{r}(n + 40, mut p)')
        body += [f'give{r}(move v)' if form == 'given' else f'print("last", read{r}(v))', 'try pass(n + 1, mut p)',
                 f'let keep = try kept{self.name}(n, mut p)', 'print("kept", live_allocations())', 'try pass(n + 2, mut p)']
        if form == 'loop': body = ['mut n = start', 'while n < start + 2 {', *indented([*body, f'print("all", {self.sum()})', 'n = n + 1']), '}']
        if form == 'matched':
            if self.spare: body.append('print("spare", spare.id, see(spare.data))')
            spare = 'spare' if self.spare else 'spare: _'
            body = [f'let held = try makeE{r}(n, mut p)', 'try pass(n + 3, mut p)', 'match move held {',
                    *indented([f'E{r}.One {{ v, {spare} }}, E{r}.Two {{ more: _, {spare}, n: _, v }} {{', *indented([*body, 'return move keep']), '}',
                               f'E{r}.Number(number) {{ print("number", number) }}']), '}']
        if form == 'matched': last = [f'return try kept{self.name}(n, mut p)']
        else: last = [f'let result = try kept{self.name}(n, mut p)' if form == 'loop' else 'let result = move keep']
        outside = ['let far = try loud(700, mut p)', 'let near = try own(800, mut p)']
        after = ['print("far", see(near), far.id, see(far.data))'] if refs else []
        if form != 'matched': last += [*(after if form != 'taken' else []), 'return move result']
        if refs and form != 'taken': body = [*outside, *body]
        start = 'start' if form == 'loop' else 'n'
        head = f'fn {self.name}({"v: " + r + ", " if form == "taken" else ""}{start}: i32, p: mut i32) -> Error![{self.count}]Buffer(u8) {{'
        call = [f'let keep = try {self.name}(n, mut p)']
        if form == 'taken': call = [*(outside if refs else []), f'let v = try make{r}(n, mut p{refs})', f'let keep = try {self.name}(move v, n, mut p)', *after]
        return '\n'.join([f'fn kept{self.name}(n: i32, p: mut i32) -> Low![{self.count}]Buffer(u8) {{',
                          f'    return [{self.count}]Buffer(u8) {{ {owned(*range(100, 100 + self.count)).format(n="n")} }}', '}',
                          head, *indented([*body, *last]), '}', f'fn on{self.name}(n: i32, p: mut i32) -> Error!void {{',
                          *indented([*call, 'let more = try own(n + 300, mut p)', 'let last = try own(n + 301, mut p)',
                                     f'print("all", {self.sum()}, see(more), see(last), live_allocations())']), '}'])

    def sum(self): return ' + '.join(f'see(keep[{i}]) * {i + 1}' for i in range(self.count))

    def kept(self, n): return sum(see(n + 100 + i) * (i + 1) for i in range(self.count))

    def make_kept(self, world, n):
        world.make([(lambda i=i: world.own(n + 100 + i), lambda: self.free(world, 1)) for i in range(self.count)])

    @staticmethod
    def free(world, count): world.live -= count

    def outside(self, world, scope):
        """The values behind the references, and what ends both."""
        LOUD[0].make(world, 700)
        far = scope.add(lambda: LOUD[0].end(world, 700))
        world.own(800)
        near = scope.add(lambda: self.free(world, 1))
        return near, far

    def after(self, world, scope, places):
        world.out.append(f'far {see(800)} 700 {see(700)}')
        for end in places: scope.drop(end)

    def turn(self, world, scope, n, v, later=lambda: None):
        """From the first read of the value on; v ends it, or is None where it is still to be made."""
        r, out = self.record, world.out
        if v is None:
            r.make(world, n)
            v = scope.add(lambda: r.end(world, n))
        out.append(f'first {r.read(n)} {world.live}')
        world.passed(n)
        shown = n
        if self.form == 'replaced':
            r.make(world, n + 40)
            scope.drop(v)
            shown = n + 40
            v = scope.add(lambda: r.end(world, n + 40))
        out.append(f'given {n}' if self.form == 'given' else f'last {r.read(shown)}')
        scope.drop(v)
        world.passed(n + 1)
        self.make_kept(world, n)
        keep = scope.add(lambda: self.free(world, self.count))
        out.append(f'kept {world.live}')
        world.passed(n + 2)
        return keep

    def go(self, world, n, v):
        """The function: its buffers are left alive."""
        r = self.record
        with Scope() as scope:
            if self.form == 'matched':
                spare = lambda: LOUD[0].end(world, n + 500)  # noqa: E731
                value = (lambda: r.make(world, n), lambda: r.end(world, n))
                other = (lambda: LOUD[0].make(world, n + 500), spare)
                more = (lambda: world.own(n + 501), lambda: self.free(world, 1))
                if n % 3: world.make([value, other] if n % 3 == 1 else [more, other, value])
                held = scope.add(lambda: self.end_held(world, n))
                world.passed(n + 3)
                scope.owners.remove(held)
                if n % 3 == 0:
                    world.out.append(f'number {n}')
                    return self.make_kept(world, n)
                if n % 3 == 2: self.free(world, 1)
                if not self.spare: spare()
                # The arm binds v before the spare, or the other way round in the second variant: the first pattern counts.
                v = scope.add(value[1])
                if self.spare: scope.add(spare)
                scope.owners.remove(self.turn(world, scope, n, v))
                if self.spare:
                    world.out.append(f'spare {n + 500} {see(n + 500)}')
                    scope.drop(spare)
                return None
            places = self.outside(world, scope) if r.refs and self.form != 'taken' else None
            if v: scope.add(v)
            if self.form == 'loop':
                for m in (n, n + 1):
                    with Scope() as inner:
                        self.turn(world, inner, m, None)
                        world.out.append(f'all {self.kept(m)}')
                self.make_kept(world, n + 2)
            else: scope.owners.remove(self.turn(world, scope, n, v))
            if places: self.after(world, scope, places)

    def end_held(self, world, n):
        if n % 3 == 1:
            LOUD[0].end(world, n + 500)
            self.record.end(world, n)
        elif n % 3 == 2:
            self.record.end(world, n)
            LOUD[0].end(world, n + 500)
            self.free(world, 1)

    def run(self, n, points):
        """What a call prints, and the points that it did not use."""
        world, r = World(points), self.record
        try:
            with Scope() as scope:
                places = v = None
                if self.form == 'taken':
                    if r.refs: places = self.outside(world, scope)
                    r.make(world, n)
                    v = lambda: r.end(world, n)  # noqa: E731
                self.go(world, n, v)
                scope.add(lambda: self.free(world, self.count))
                if places: self.after(world, scope, places)
                for i in (300, 301):
                    world.own(n + i)
                    scope.add(lambda: self.free(world, 1))
                world.out.append(f'all {self.kept(n + 2 if self.form == "loop" else n)} {see(n + 300)} {see(n + 301)} {world.live}')
        except Failed as error: world.out.append(f'{error} {world.live}')
        return world.out, world.points


def indented(lines): return ['    ' + line for line in lines]


def generate(seed):
    """(source, output)."""
    rng = random.Random(f'records:{seed}')
    parts, main, out = [PRELUDE], [], []
    for index in range(RECORDS):
        record = Record(rng, index)
        parts.append(record.declare())
        for w in range(WAYS):
            way = Way(rng, record, w)
            parts.append(way.text())
            base = rng.randrange(600)
            points = max(10_000 - way.run(base + i, 10_000)[1] for i in range(3)) + 3  # so that each kind of value ends its call too
            main += [f'for point in 1 as i32..{points + 1} {{', f'    print("{way.name}", point)', '    mut left = point',
                     f'    on{way.name}({base} + point % 3, mut left) catch |e| {{ failed(e) }}', '    print("live", live_allocations())', '}']
            for point in range(1, points + 1): out += [f'{way.name} {point}', *way.run(base + point % 3, point)[0], 'live 0']
    return '\n'.join([*parts, 'fn main() {', *indented(main), '}', '']), ''.join(line + '\n' for line in out)


if __name__ == '__main__':
    raise SystemExit(number_programs.whole_programs(generate, __doc__))
