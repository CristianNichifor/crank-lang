#!/usr/bin/env python3
"""Random programs whose owners end on every way out, with a failure injected at each point in turn.

    python3 tools/checks/destruction_programs.py --seeds 0:20
    python3 tools/checks/destruction_programs.py --seed 7 --show

A program has nested records, enums, arrays, buffers and generic records of owners: a type whose Cleanup
prints, buffers and `own fn` closures that capture owners. Two functions make, move, take apart, match and
replace such values between loops, deferred calls and early exits. Each owner takes one unit of fuel, and
the program runs again with 1, 2, 3.. units, so that it fails at each of these points in turn.

Every value with a Cleanup prints its number when it is made and when it ends. So the rules need no copy of
the compiler's cleanup: a number that was made ends exactly once, and live_allocations() is 0 after each run.
Each buffer is filled with its number and read back later, since storage that is freed twice gets two owners.
The same program is written a second time with each `_` that ignores an owner as a name that a call takes at
once; both print the same. All backends print what the interpreter prints, native under AddressSanitizer and
UBSan.
"""
import collections
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import number_programs  # noqa: E402

RUNS = 24  # with more fuel each time; the last one has enough
HEAVY = 40  # owners in one value: above this the runs get no further than making it
PRELUDE = '''import "base:cleanup"
import "base:mem"
error Er { include mem.Error, include mem.ArenaError, Fuel, Other }
type C { fuel: i64, id: i64 }
type L { id: i64, d: Buffer(u8) }
impl cleanup.Cleanup for L { fn cleanup(self: mut Self) { print("end", self.id) } }
fn fails(c: mut C) -> Er!void {
    c.fuel -= 1
    if c.fuel == 0 { fail Er.Fuel }
}
fn make_L(space: mut Arena, c: mut C) -> Er!L {
    try fails(mut c)
    c.id += 1
    mut h = system_allocator()
    let made = L { id: c.id, d: try buffer.reserve(u8, mut h, 4) }
    print("new", made.id)
    return move made
}
fn make_Bytes(space: mut Arena, c: mut C) -> Er!Buffer(u8) {
    try fails(mut c)
    mut h = system_allocator()
    c.id += 1
    return try buffer.fill(mut h, 8, (c.id % 251) as u8)
}
fn seen_L(v: ref L) -> i64 { return v.id }
fn seen_I(v: i64) -> i64 { return v }
fn seen_Bytes(v: ref Buffer(u8)) -> i64 {
    for i in 0..8 { if v[i] != v[0] { return -100000 } }
    return v[0] as i64
}
fn make_I(space: mut Arena, c: mut C) -> Er!i64 {
    c.id += 1
    return c.id
}
fn keep(comptime T: Type, v: T) -> T { return move v }
fn late(comptime T: Type, v: T, c: mut C) -> Er!T {
    try fails(mut c)
    return move v
}
'''
CLOSURES = '''fn make_F(space: mut Arena, c: mut C) -> Er!own fn(i64) -> i64 {
    try fails(mut c)
    c.id += 1
    let n = c.id
    if n % 3 == 0 { return try closure_in(mut space, fn [copy n](x: i64) -> i64 { return x + n }) }
    let l = try make_L(mut space, mut c)
    if n % 3 == 1 { return try closure_in(mut space, fn [move l](x: i64) -> i64 { return x + l.id }) }
    let g = try closure_in(mut space, fn [move l, copy n](x: i64, y: i64) -> i64 { return x * n + l.id + y })
    let l2 = try make_L(mut space, mut c)
    return try closure_in(mut space, fn [move g, move l2](x: i64) -> i64 { return g(x, 1) + l2.id })
}
fn seen_F(v: ref own fn(i64) -> i64) -> i64 { return v(1) }
'''
MAIN = f'''fn one(which: i64, fuel: i64) -> Er!i64 {{
    mut h = system_allocator()
    mut space = try arena(mut h, 60000)
    mut c = C {{ fuel: fuel, id: fuel % 7 }}
    if which == 0 {{ return try go0(mut space, mut c) }}
    return try go1(mut space, mut c)
}}
fn main() -> Er!void {{
    for which in 0..2 {{ for step in 1..{RUNS + 1} {{
        print("run", which, step)
        mut fuel = step as i64 * STEP
        if step == {RUNS} {{ fuel = 100000 }}
        let x = one(which as i64, fuel) catch |e| {{
            print("error", error_name(e), live_allocations())
            continue
        }}
        print("value", x, live_allocations())
    }} }}
}}
'''
BASIC = {'L': 'L', 'Bytes': 'Buffer(u8)', 'I': 'i64', 'F': 'own fn(i64) -> i64'}
WEIGHT = {'L': 3, 'Bytes': 1, 'I': 0, 'F': 9}
# A field is the name of a type here, ('array', n, name) or ('buffer', name).


class Made:
    """A type of the program: a record with fields, or an enum with (name, form, fields) variants."""

    def __init__(self, text, fields=(), variants=(), cleanup=False):
        self.text, self.fields, self.variants, self.cleanup = text, list(fields), list(variants), cleanup

    def every_field(self): return [f for _, f in self.fields] + [f for _, _, fields in self.variants for _, f in fields]


class Writer:
    def __init__(self, seed, explicit):
        self.rng, self.explicit = random.Random(seed), explicit
        self.count, self.types, self.weight, self.takers, self.out = 0, {}, dict(WEIGHT), {}, []
        self.closures, self.quiet = self.rng.random() < 0.5, self.rng.random() < 0.3

    def name(self, start='v'):
        self.count += 1
        return f'{start}{self.count}'

    # Types

    def text(self, field):
        if isinstance(field, str): return BASIC.get(field) or self.types[field].text
        return f'[{field[1]}]{self.text(field[2])}' if field[0] == 'array' else f'Buffer({self.text(field[1])})'

    def owns(self, field):
        if isinstance(field, str): return field != 'I'
        return field[0] == 'buffer' or self.owns(field[2])

    def heavy(self, field): return self.weight[field] if isinstance(field, str) else (field[1] if field[0] == 'array' else 1) * self.weight[field[-1]]

    def prints(self, field):
        """Whether the end of such a value prints: then it may not end at a place that only a branch reaches."""
        if not isinstance(field, str): return self.prints(field[-1])
        made = self.types.get(field)
        return field in {'L', 'F'} if made is None else made.cleanup or any(map(self.prints, made.every_field()))

    def field(self, plain=False):
        rng = self.rng
        name = rng.choice((['Bytes'] * 5 if self.quiet else ['L', 'L', 'L', 'Bytes']) + ['I'] + ['F'] * self.closures + [*self.types] * 2)
        shape = rng.random()
        if plain: return 'L' if name == 'F' else name
        if shape < 0.12: return 'array', rng.randint(2, 3), name
        return ('buffer', name) if shape < 0.17 and name != 'F' else name

    def plain_owner(self):
        """A field of a record whose destruction has many steps and prints nothing."""
        return self.rng.choice(('Bytes', 'Bytes', 'Bytes', 'Bytes', ('array', 2, 'Bytes'), ('array', 3, 'Bytes'), ('buffer', 'Bytes')))

    def seen(self, field, place):
        """The text of a number that is made of all that a place holds."""
        if isinstance(field, str): return f'seen_{field}({place})'
        return ' + '.join(self.seen(field[-1], f'{place}[{at}]') for at in range(field[1] if field[0] == 'array' else 2))

    def seer(self, name, made):
        def total(fields, place): return ' + '.join(f'({self.seen(f, place(field))}) * {at}' for at, (field, f) in enumerate(fields, 1)) or '0'
        lines = [f'fn seen_{name}(v: ref {made.text}) -> i64 {{']
        if made.fields: lines.append(f'    return {total(made.fields, lambda field: "v." + field)}')
        else:
            lines.append('    match borrow v {')
            for variant, how, fields in made.variants:
                head = {'unit': '', 'value': '(x_)', 'fields': f' {{ {", ".join(f"{field}: x{field}" for field, _ in fields)} }}'}[how]
                lines.append(f'        {name}.{variant}{head} {{ return {total(fields, lambda field: "x" + field)} }}')
            lines.append('    }')
        return '\n'.join([*lines, '}'])

    def make(self, field):
        """The text of a new value."""
        if isinstance(field, str): return f'try make_{field}(mut space, mut c)'
        if field[0] == 'array': return f'{self.text(field)} {{ {", ".join([self.make(field[2])] * field[1])} }}'
        return f'try make_buffer_{field[1]}(mut space, mut c)'

    def write_types(self):
        rng = self.rng
        for index in range(rng.randint(3, 6)):
            name, form, lines = f'T{index}', rng.choice(('record', 'record', 'enum', 'enum', 'generic', 'large', 'huge')), []
            if form == 'generic':
                held = self.field(plain=True)
                made = Made(f'{name}({self.text(held)})', [('p', held), ('q', held), ('r', 'L')])
                lines.append(f'type {name}(comptime T: Type) {{ p: T, q: T, r: L }}')
            elif form == 'enum':
                variants = []
                for at in range(rng.randint(2, 5)):
                    shape = rng.random()
                    fields = [] if shape < 0.15 else [('_', self.field())] if shape < 0.55 else [(f'f{i}', self.field()) for i in range(rng.randint(1, 4))]
                    variants.append((f'V{at}', 'unit' if shape < 0.15 else 'value' if shape < 0.55 else 'fields', fields))
                if not any(self.owns(f) for _, _, fields in variants for _, f in fields): variants.append(('V9', 'value', [('_', 'L')]))
                made = Made(name, variants=variants)
                shown = {'unit': lambda v, fs: v, 'value': lambda v, fs: f'{v}({self.text(fs[0][1])})', 'fields': lambda v, fs: f'{v} {{ {self.declared(fs)} }}'}
                lines.append(f'enum {name} {{ {", ".join(shown[how](v, fields) for v, how, fields in variants)} }}')
            else:
                if form == 'huge': fields = [(f'f{i}', self.plain_owner()) for i in range(rng.randint(5, 26))]
                else: fields = [(f'f{i}', self.field()) for i in range(rng.randint(1, 4) if form == 'record' else rng.randint(5, 9))]
                if not any(self.owns(f) for _, f in fields): fields.append(('z', 'L'))
                made = Made(name, fields, cleanup=rng.random() < 0.2)
                lines.append(f'type {name} {{ {self.declared(fields)}{", tag: i64" if made.cleanup else ""} }}')
                if made.cleanup: lines.append(f'impl cleanup.Cleanup for {name} {{ fn cleanup(self: mut Self) {{ print("end", self.tag) }} }}')
            weight = max([sum(self.heavy(f) for _, f in made.fields), *(sum(self.heavy(f) for _, f in fields) for _, _, fields in made.variants)])
            if weight > HEAVY: continue
            self.types[name], self.weight[name] = made, weight
            self.out += lines
        for held in sorted({f[1] for made in self.types.values() for f in made.every_field() if f[0] == 'buffer'}):
            self.out.append(f'''fn make_buffer_{held}(space: mut Arena, c: mut C) -> Er!Buffer({self.text(held)}) {{
    mut h = system_allocator()
    mut b = try buffer.reserve({self.text(held)}, mut h, 2)
    for i in 0..2 {{
        let x = {self.make(held)}
        try buffer.push(mut b, {"move " if self.owns(held) else ""}x)
    }}
    return move b
}}''')
        for name, made in self.types.items(): self.out += [self.maker(name, made), self.seer(name, made)]

    def declared(self, fields): return ', '.join(f'{name}: {self.text(f)}' for name, f in fields)

    def maker(self, name, made):
        def literal(head, fields, end=''): return f'{head} {{ {", ".join(f"{field}: {self.make(f)}" for field, f in fields)}{end} }}'
        lines = [f'fn make_{name}(space: mut Arena, c: mut C) -> Er!{made.text} {{']
        if made.cleanup: lines += [f'    let made = {literal(made.text, made.fields, ", tag: try make_I(mut space, mut c)")}', '    print("new", made.tag)', '    return move made']
        elif made.fields: lines.append(f'    return {literal(made.text, made.fields)}')
        else:
            lines += ['    c.id += 1', f'    let which = c.id % {len(made.variants)}']
            for at, (variant, how, fields) in enumerate(made.variants):
                head = f'{name}.{variant}'
                value = head if how == 'unit' else f'{head}({self.make(fields[0][1])})' if how == 'value' else literal(head, fields)
                lines.append(f'    if which == {at} {{ return {value} }}' if at < len(made.variants) - 1 else f'    return {value}')
        return '\n'.join([*lines, '}'])

    # Statements. `mine` holds the owners (name, type) that this block made or took and may still use.

    def end(self, field, name):
        """A call that takes a value and lets it end."""
        text = self.text(field)
        taker = 'take_' + re.sub(r'\W+', '_', text)
        self.takers[taker] = f'fn {taker}(v: {text}) {{ }}'
        return f'{taker}(move {name})'

    def new_owner(self, mine, loop, pad):
        rng, name = self.rng, self.name()
        kind = rng.choice([*self.types, 'L', *['F'] * self.closures])
        made, how, lines = self.make(kind), rng.random(), []
        if kind != 'F' and how < 0.15: made = f'keep({made})'
        elif kind != 'F' and how < 0.3:
            lines.append(f'{pad}let early_{name} = {made}')
            made = f'try late(move early_{name}, mut c)'
        elif kind != 'F' and how < 0.4:
            leave = 'continue' if loop and rng.random() < 0.5 else 'return 5'
            mine.append((name, kind))
            return [f'{pad}let {name} = {made.removeprefix("try ")} catch |e| {{ print("caught", error_name(e)) {leave} }}']
        replaced = rng.random() < 0.5
        mine.append((name, kind))
        return [*lines, f'{pad}{"mut" if replaced else "let"} {name} = {made}', *[f'{pad}{name} = {self.make(kind)}'] * replaced]

    def give_away(self, mine, pad):
        name, kind = mine.pop(self.rng.randrange(len(mine)))
        if self.rng.random() < 0.5 and not self.prints(kind):
            return [f'{pad}if c.id % 2 == {self.rng.randrange(2)} {{ {self.end(kind, name)} }} else {{ print("kept", c.fuel) }}']
        return [pad + self.end(kind, name)]

    def take_apart(self, mine, pad):
        """One field is moved out; the other owners in the record end at once."""
        rng = self.rng
        name, kind = rng.choice([owner for owner in mine if self.whole(owner[1])])
        mine.remove((name, kind))
        part = f'let {self.name("_part")} = move {name}.{rng.choice([field for field, f in self.types[kind].fields if self.owns(f)])}'
        if not self.prints(kind) and rng.random() < 0.5: part = f'if c.id % 2 == 0 {{ {part} }}'
        return [pad + part] + [f'{pad}try fails(mut c)'] * (rng.random() < 0.6)

    def whole(self, kind): return kind in self.types and bool(self.types[kind].fields) and not self.types[kind].cleanup

    def statements(self, depth, mine, loop, indent):
        rng, pad, lines, mine = self.rng, '    ' * indent, [], list(mine)
        enums = [name for name, made in self.types.items() if made.variants]
        for _ in range(rng.randint(1, 3) if depth else rng.randint(2, 4)):
            what = rng.random()
            closures = [name for name, kind in mine if kind == 'F']
            if what < 0.26 or not mine and what < 0.5: lines += self.new_owner(mine, loop, pad)
            elif what < 0.33 and mine: lines += self.give_away(mine, pad)
            elif what < 0.42 and any(self.whole(kind) for _, kind in mine): lines += self.take_apart(mine, pad)
            elif what < 0.7 and depth < 2 and enums:
                have = [owner for owner in mine if owner[1] in enums]
                if have and rng.random() < 0.6:
                    name, kind = rng.choice(have)
                    mine.remove((name, kind))
                    lines += self.match(kind, f'move {name}', depth, loop, indent)
                else:
                    kind = rng.choice(enums)
                    lines += self.match(kind, self.make(kind), depth, loop, indent)
            elif what < 0.78 and depth < 2:
                lines += [f'{pad}for {self.name("_i")} in 0..{rng.randint(2, 3)} {{', *self.statements(depth + 1, [], True, indent + 1), pad + '}']
            elif what < 0.84: lines.append(f'{pad}defer print("deferred", {self.count})')
            elif what < 0.9: lines.append(f'{pad}try fails(mut c)')
            elif what < 0.95 and closures: lines.append(f'{pad}print("call", {rng.choice(closures)}(3))')
            elif mine:
                name, kind = rng.choice(mine)
                lines.append(f'{pad}print("seen", {self.seen(kind, name)})')
            else: lines.append(f'{pad}print("here", c.id)')
        if depth and rng.random() < 0.35: lines.append(pad + rng.choice(['return 7', 'fail Er.Other', *['break', 'continue'] * 2 * loop]))
        return lines

    def match(self, kind, value, depth, loop, indent):
        rng, pad, variants = self.rng, '    ' * indent, list(self.types[kind].variants)
        rng.shuffle(variants)
        rest = [variants.pop() for _ in range(rng.randint(1, len(variants) - 1))] if rng.random() < 0.45 else []
        lines = [f'{pad}match {value} {{']
        for variant in variants:
            names = {field: self.name() if rng.random() < 0.45 else None for field, _ in variant[2]}
            mine = [(names[field], f) for field, f in variant[2] if names[field] and isinstance(f, str) and self.owns(f)]
            body = self.statements(depth + 1, mine, loop, indent + 2)
            for field, f in variant[2]:  # a name that is bound must be used
                if names[field] and names[field] not in ' '.join(body):
                    body.insert(0, f'{pad}        {self.end(f, names[field]) if self.owns(f) else f"print({names[field]})"}')
            lines += self.arm(kind, variant, names, [f'{pad}        print("arm {kind}.{variant[0]}")', *body], indent)
        if rest:
            body = [f'{pad}        print("arm rest")', *self.statements(depth + 1, [], loop, indent + 2)]
            if not self.explicit: lines += [f'{pad}    _ {{', *body, f'{pad}    }}']
            else:
                for variant in rest: lines += self.arm(kind, variant, dict.fromkeys(field for field, _ in variant[2]), body, indent)
        return [*lines, pad + '}']

    def arm(self, kind, variant, names, body, indent):
        (name, how, fields), pad, ends = variant, '    ' * indent, []
        if self.explicit:  # what an arm ignores ends before its body, the last field first
            for field, f in fields:
                if names[field] is None and self.owns(f):
                    names = {**names, field: f'_ignored{indent}{name}{field.strip("_")}'}
                    ends.insert(0, f'{pad}        {self.end(f, names[field])}')
        shown = {field: names[field] or '_' for field in names}
        head = {'unit': '', 'value': f'({shown.get("_")})', 'fields': f' {{ {", ".join(f"{field}: {to}" for field, to in shown.items())} }}'}[how]
        return [f'{pad}    {kind}.{name}{head} {{', *ends, *body, f'{pad}    }}']


def generate(seed, explicit=False):
    writer = Writer(seed, explicit)
    writer.write_types()
    bodies = ['\n'.join([f'fn go{at}(space: mut Arena, c: mut C) -> Er!i64 {{', *writer.statements(0, [], False, 1), '    print("done")', '    return 0', '}'])
              for at in range(2)]
    return '\n'.join([PRELUDE + CLOSURES * writer.closures, *writer.out, *writer.takers.values(), *bodies, MAIN.replace('STEP', str(writer.rng.choice((1, 1, 2, 3))))])


def broken(output):
    """The first run that ends a value never or twice, or keeps storage: the rules above, on the printed lines."""
    for run in output.split('run ')[1:]:
        head, *lines = run.splitlines()
        made, ended = (collections.Counter(line.split()[1] for line in lines if line.startswith(word)) for word in ('new ', 'end '))
        for number in sorted(made | ended, key=int):
            if made[number] != ended[number]: return f'run {head}: value {number} was made {made[number]} and ended {ended[number]} times'
        if not re.fullmatch(r'(error|value) .* 0', lines[-1] if lines else ''): return f'run {head}: storage is live at the end: {lines[-1:]}'
    return None


def problems(seed, folder, backends):
    from crank_lang.frontend.frontend import Fault
    found = []
    try: runs = number_programs.run_all(generate(seed), 1, folder, backends=backends)
    except Fault as fault: return [f'refused: {fault.diagnostic.code} {fault.diagnostic.message}']
    status, wanted = runs.pop('interpreter')[0]
    if status != 'done': return [f'interpreter: {status} after {wanted[-200:]!r}']
    if wrong := broken(wanted): found.append(f'interpreter: {wrong}')
    runs |= {'interpreter, with names for _': number_programs.run_all(generate(seed, explicit=True), 1, folder, backends=())['interpreter']}
    for backend, [(status, printed)] in runs.items():
        if (status, printed) != ('done', wanted): found.append(f'{backend}: {status}: {number_programs.first_difference(printed, wanted)}')
    return found


if __name__ == '__main__':
    raise SystemExit(number_programs.whole_programs(generate, __doc__, problems=problems))
