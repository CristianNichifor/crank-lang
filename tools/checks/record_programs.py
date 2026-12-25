#!/usr/bin/env python3
"""Random programs about the end of large records and enums, compared with a Python model.

    python3 tools/checks/record_programs.py --seeds 0:60
    python3 tools/checks/record_programs.py --seed 7 --show

A record holds buffers, fixed arrays of owners, buffers of buffers, slabs, options, enums, other
records and values with a Cleanup impl, so many that its destruction has a number of steps about
one of the limits of crank_lang/ir/destruction_functions.py. A function makes one, reads it for
the last time before its end, and allocates again: what a second release of the old owners would
free or overwrite is then in use. An error may leave the function before or after the last use,
the value may be replaced, given away or made in a loop. Every byte that was written is read
back, beside the number of live allocations. The model follows "Destruction order" of SPEC.md.
"""
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.ir.destruction_functions import LONG, VERY_LONG  # noqa: E402
from tools.checks import number_programs  # noqa: E402

RECORDS, WAYS = 3, 4
PRELUDE = '''import "base:cleanup"
import "base:mem"
import "core:option"
error Error { include mem.Error, include mem.SlabError, Asked = "asked" }
type Pair { left: Buffer(u8), right: Buffer(u8) }
type Inner { few: [2]Buffer(u8), one: Buffer(u8) }
type Loud { id: i32, data: Buffer(u8) }
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Self) { print("drop", self.id, self.data[0]) } }
enum Choice { Few([2]Buffer(u8)), Two { a: Buffer(u8), b: Buffer(u8) }, Number(i64), None }
fn own(n: i32) -> mem.Error!Buffer(u8) {
    mut heap = system_allocator()
    mut made = try buffer.reserve(u8, mut heap, 8)
    try buffer.push(mut made, (n % 251) as u8)
    try buffer.push(mut made, (n % 13) as u8)
    return move made
}
fn see(v: ref Buffer(u8)) -> i64 { return v[0] as i64 * 100 + v[1] as i64 }
fn nested(n: i32) -> mem.Error!Buffer(Buffer(u8)) {
    mut heap = system_allocator()
    mut made = try buffer.reserve(Buffer(u8), mut heap, 2)
    try buffer.push(mut made, try own(n))
    try buffer.push(mut made, try own(n + 1))
    return move made
}
fn rows(n: i32) -> Error!Slab(i32) {
    mut heap = system_allocator()
    mut made = try slab_reserve(i32, mut heap, 3)
    for i in 0..n % 3 + 1 { let _id = try slab_push(mut made, i) }
    return move made
}
fn maybe(n: i32) -> mem.Error!option.Option(Buffer(u8)) {
    if n % 3 == 0 { return option.Option(Buffer(u8)).None }
    return option.Option(Buffer(u8)).Some(try own(n))
}
fn see_maybe(v: ref option.Option(Buffer(u8))) -> i64 {
    match borrow v {
        option.Option(Buffer(u8)).Some(data) { return see(data) }
        option.Option(Buffer(u8)).None { return -1 }
    }
}
fn choice(n: i32) -> mem.Error!Choice {
    if n % 4 == 0 { return Choice.Few([2]Buffer(u8) { try own(n), try own(n + 1) }) }
    if n % 4 == 1 { return Choice.Two { a: try own(n), b: try own(n + 1) } }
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
'''


def see(n): return n % 251 * 100 + n % 13


class Kind:
    """A type of field: its steps, how it is made and read, and what the number n leaves alive, shows and prints at its end."""
    def __init__(self, ty, steps, made, read, live, shown, ended=lambda n: []):
        self.ty, self.steps, self.made, self.read, self.live, self.shown, self.ended = ty, steps, made, read, live, shown, ended


def loud(n): return f'drop {n} {n % 251}'


def pair(n): return see(n) + see(n + 1)


def chosen(n): return (pair(n), pair(n), n, -1)[n % 4]


BUFFER = Kind('Buffer(u8)', 4, 'try own({n})', 'see({x})', lambda n: 1, see)
KINDS = [
    Kind('[2]Buffer(u8)', 6, '[2]Buffer(u8) {{ try own({n}), try own({n} + 1) }}', 'see({x}[0]) + see({x}[1])', lambda n: 2, pair),
    Kind('[3]Pair', 12, '[3]Pair {{ ' + ', '.join(f'Pair {{{{ left: try own({{n}} + {2 * i}), right: try own({{n}} + {2 * i + 1}) }}}}' for i in range(3)) + ' }}',
         ' + '.join(f'see({{x}}[{i}].{side})' for i in range(3) for side in ('left', 'right')), lambda n: 6, lambda n: sum(see(n + i) for i in range(6))),
    Kind('Inner', 12, 'Inner {{ few: [2]Buffer(u8) {{ try own({n}), try own({n} + 1) }}, one: try own({n} + 2) }}', 'see({x}.few[0]) + see({x}.few[1]) + see({x}.one)',
         lambda n: 3, lambda n: pair(n) + see(n + 2)),
    Kind('Buffer(Buffer(u8))', 8, 'try nested({n})', 'see({x}[0]) + see({x}[1])', lambda n: 3, pair),
    Kind('Slab(i32)', 4, 'try rows({n})', '{x}.len as i64', lambda n: 1, lambda n: n % 3 + 1),
    Kind('option.Option(Buffer(u8))', 8, 'try maybe({n})', 'see_maybe({x})', lambda n: int(n % 3 != 0), lambda n: see(n) if n % 3 else -1),
    Kind('Choice', 20, 'try choice({n})', 'see_choice({x})', lambda n: 2 if n % 4 < 2 else 0, chosen),
    Kind('[2]Choice', 22, '[2]Choice {{ try choice({n}), try choice({n} + 1) }}', 'see_choice({x}[0]) + see_choice({x}[1])',
         lambda n: sum(2 for i in (n, n + 1) if i % 4 < 2), lambda n: chosen(n) + chosen(n + 1)),
]
LOUD = [
    Kind('Loud', 8, 'Loud {{ id: {n}, data: try own({n}) }}', 'see({x}.data)', lambda n: 1, see, lambda n: [loud(n)]),
    Kind('[2]Loud', 10, '[2]Loud {{ Loud {{ id: {n}, data: try own({n}) }}, Loud {{ id: {n} + 1, data: try own({n} + 1) }} }}',
         'see({x}[0].data) + see({x}[1].data)', lambda n: 2, pair, lambda n: [loud(n), loud(n + 1)]),
]


class Record:
    def __init__(self, rng, index):
        self.name = f'R{index}'
        wanted = rng.choice((LONG, VERY_LONG)) + rng.choice((-6, -2, 0, 0, 2, 6))
        kinds, steps = [KINDS[0]], KINDS[0].steps  # always a fixed array: its elements are not zero after an ordinary drop
        others = KINDS + LOUD if rng.random() < .4 else KINDS
        while steps < wanted:
            kind = rng.choice(others) if rng.random() < .3 else BUFFER
            if kind.steps > wanted - steps + 2: kind = BUFFER
            kinds.append(kind)
            steps += kind.steps
        rng.shuffle(kinds)
        self.fields = [(f'f{i}', kind, 7 * i) for i, kind in enumerate(kinds)]
        self.own = rng.random() < .15  # a Cleanup impl of the record: such a value is forgotten where it ends

    def declare(self):
        lines = [f'type {self.name} {{ id: i32, {", ".join(f"{f}: {kind.ty}" for f, kind, _ in self.fields)} }}']
        if self.own: lines.append(f'impl cleanup.Cleanup for {self.name} {{ fn cleanup(self: mut Self) {{ print("end", self.id) }} }}')
        made = ', '.join(f'{f}: {kind.made.format(n=f"(n + {at})")}' for f, kind, at in self.fields)
        read = ' + '.join(f'({kind.read.format(x="v." + f)}) * {i + 1}' for i, (f, kind, _) in enumerate(self.fields))
        return '\n'.join([*lines, f'fn make{self.name}(n: i32) -> Error!{self.name} {{ return {self.name} {{ id: n, {made} }} }}',
                          f'fn read{self.name}(v: ref {self.name}) -> i64 {{ return {read} }}', f'fn give{self.name}(v: {self.name}) {{ print("given", v.id) }}'])

    def read(self, n): return sum(kind.shown(n + at) * (i + 1) for i, (_, kind, at) in enumerate(self.fields))

    def live(self, n): return sum(kind.live(n + at) for _, kind, at in self.fields)

    def end(self, n, out):
        if self.own: out.append(f'end {n}')
        for _, kind, at in reversed(self.fields): out.extend(kind.ended(n + at))


class Way:
    """A function that ends a value of the record before it allocates again, and returns the new buffers."""
    def __init__(self, rng, record, index):
        self.record, self.name = record, f'go{record.name}_{index}'
        self.form = rng.choice(('made', 'made', 'taken', 'loop', 'replaced', 'given'))
        self.count = rng.choice((2, 5, 12))
        self.early, self.late = rng.random() < .5, rng.random() < .5

    def text(self):
        r, taken = self.record.name, self.form == 'taken'
        body = [] if taken else [f'{"mut" if self.form == "replaced" else "let"} v = try make{r}(n)']
        body.append(f'print("first", read{r}(v), live_allocations())')
        if self.early: body.append('if kind == 1 { fail Error.Asked }')
        if self.form == 'replaced': body.append(f'v = try make{r}(n + 40)')
        body.append(f'give{r}(move v)' if self.form == 'given' else f'print("last", read{r}(v))')
        body.append(f'let keep = try kept{self.name}(n)')
        body.append('print("kept", live_allocations())')
        if self.late: body.append('if kind == 2 { fail Error.Asked }')
        if self.form == 'loop':
            body = ['mut n = start', 'while n < start + 2 {', *indented(body), f'    print("all", {self.sum()})', '    n = n + 1', '}']
        body.append(f'return try kept{self.name}(n)' if self.form == 'loop' else 'return move keep')
        head = f'fn {self.name}({"v: " + r + ", " if taken else ""}{"start" if self.form == "loop" else "n"}: i32, kind: i32) -> Error![{self.count}]Buffer(u8) {{'
        call = f'try {self.name}({f"try make{r}(n), " if taken else ""}n, kind)'
        return '\n'.join([f'fn kept{self.name}(n: i32) -> mem.Error![{self.count}]Buffer(u8) {{',
                          f'    return [{self.count}]Buffer(u8) {{ {", ".join(f"try own(n + {100 + i})" for i in range(self.count))} }}', '}',
                          head, *indented(body), '}', f'fn on{self.name}(n: i32, kind: i32) -> Error!void {{',
                          *indented([f'let keep = {call}', 'let more = try own(n + 300)', 'let last = try own(n + 301)',
                                     f'print("all", {self.sum()}, see(more), see(last), live_allocations())']), '}'])

    def sum(self): return ' + '.join(f'see(keep[{i}]) * {i + 1}' for i in range(self.count))

    def kept(self, n): return sum(see(n + 100 + i) * (i + 1) for i in range(self.count))

    def run(self, start, kind, out):
        """What a call prints; whether it fails."""
        r = self.record
        for n in (start, start + 1) if self.form == 'loop' else (start,):
            out.append(f'first {r.read(n)} {r.live(n)}')
            if self.early and kind == 1:
                r.end(n, out)
                return True
            if self.form == 'replaced':
                r.end(n, out)
                n += 40
            out.append(f'given {n}' if self.form == 'given' else f'last {r.read(n)}')
            r.end(n, out)
            out.append(f'kept {self.count}')
            if self.late and kind == 2: return True
            if self.form == 'loop': out.append(f'all {self.kept(n)}')
        n = start + 2 if self.form == 'loop' else start
        out.append(f'all {self.kept(n)} {see(start + 300)} {see(start + 301)} {self.count + 2}')
        return False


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
            for kind in range(3):
                main += [f'print("{way.name}", {kind})', f'on{way.name}({base + kind}, {kind}) catch print("failed")', 'print("live", live_allocations())']
                out.append(f'{way.name} {kind}')
                if way.run(base + kind, kind, out): out.append('failed')
                out.append('live 0')
    return '\n'.join([*parts, 'fn main() {', *indented(main), '}', '']), ''.join(line + '\n' for line in out)


if __name__ == '__main__':
    raise SystemExit(number_programs.whole_programs(generate, __doc__))
