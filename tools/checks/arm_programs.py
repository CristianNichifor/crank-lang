#!/usr/bin/env python3
"""Random programs about arms that several variants with fields share, compared with a Python model.

    python3 tools/checks/arm_programs.py --seeds 0:60
    python3 tools/checks/arm_programs.py --seed 7 --show

The variants of an enum hold the same fields in another order, under other names and beside
other fields, so that one name of an arm lies at a different place, and beside different
padding, in each variant. The arms split the variants at random, bind some of the fields that
theirs have in common and drop the rest. The value is copied, moved, borrowed, made in the
match or caught as an error; an arm ends, returns, or leaves a loop. The model follows
"Enums and exhaustive matching" and "Destruction order" of SPEC.md.
"""
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import number_programs  # noqa: E402

ENUMS, WAYS = 5, 4
PRELUDE = '''import "base:cleanup"
import "base:mem"
enum Word { One, Two, Three }
type P { a: u8, b: i64, c: u16 }
type Loud { pad: u8, id: i32 }
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Self) { print("drop", self.id) } }
type Held { data: Buffer(i32), tag: u8 }
impl cleanup.Cleanup for Held { fn cleanup(self: mut Self) { print("held", self.data[1], self.tag) } }
fn peek(v: ref Loud) { print("peek", v.id) }
fn look(v: ref Held) { print("look", v.data[0], v.tag) }
fn held(k: i32) -> mem.Error!Held {
    mut heap = system_allocator()
    return Held { data: try buffer.fill(mut heap, 2, k), tag: (k % 200) as u8 }
}
fn end(v: Loud) { print("end", v.id) }
fn done(v: Held) { print("done", v.data.len, v.tag) }
'''
WORDS = ('One', 'Two', 'Three')
# type -> (bytes in an error, written from the text of a number k, printed from the name x, what is printed)
KINDS = {
    **{ty: (number_programs.WIDTH[ty] // 8, spread.write('{k}'), '{x}', spread.held) for ty, spread in number_programs.SPREAD.items()},
    'bool': (1, '{k} % 3 == 0', '{x}', lambda k: str(k % 3 == 0).lower()),
    'f32': (4, '{k} as f32 * 0.5', '({x} * 2.0) as i32', lambda k: k), 'f64': (8, '{k} as f64 * -0.25', '({x} * 4.0) as i32', lambda k: -k),
    'Word': (4, 'word({k})', '{x}', lambda k: 'Word.' + WORDS[k % 3]),
    'P': (99, 'P {{ a: ({k} % 256) as u8, b: {k} as i64 * 4294967297, c: ({k} * 60) as u16 }}', '{x}.a, {x}.b, {x}.c',
          lambda k: f'{k % 256} {k * 4294967297} {k * 60}'),
    '[3]u16': (99, '[3]u16 {{ ({k} * 60) as u16, 7, {k} as u16 }}', '{x}[0], {x}[2]', lambda k: f'{k * 60} {k}'),
    'Loud': (99, 'Loud {{ pad: 255, id: {k} }}', '{x}.id', str), 'Held': (99, 'try held({k})', '{x}.data[0]', str)}
OWNERS = {'Loud': ('peek', 'end'), 'Held': ('look', 'done')}


class Enum:
    def __init__(self, rng, index):
        self.name, self.form = f'E{index}', ('error', 'copy', 'owner', 'owner', 'generic')[index % 5]
        kinds = [k for k in KINDS if (k not in OWNERS or self.form in {'owner', 'generic'}) and (self.form != 'error' or KINDS[k][0] <= 8)]
        # The names that arms bind, each with one type; a variant holds some of them under names of its own.
        self.shared = [(f'n{i}', rng.choice(kinds)) for i in range(rng.randint(2, 5))]
        if self.form in {'owner', 'generic'} and not any(k in OWNERS for _, k in self.shared): self.shared[0] = ('n0', rng.choice(list(OWNERS)))
        self.variants = []  # (name, [(field, type, shared name or None)])
        for v in range(rng.randint(3, 7)):
            fields = [(kind, name) for name, kind in self.shared if rng.random() < .75] + [(rng.choice(kinds), None) for _ in range(rng.randint(0, 2))]
            rng.shuffle(fields)
            if self.form == 'error':
                while sum(KINDS[k][0] for k, _ in fields) > 8: fields.pop()
            named = [(name if name and rng.random() < .4 else f'f{i}', kind, name) for i, (kind, name) in enumerate(fields)]
            self.variants.append((f'V{v}', named))
        self.any = next((k for _, fields in self.variants for _, k, _ in fields if k != '[3]u16'), None) if self.form == 'generic' else None
        self.type = f'{self.name}({self.any})' if self.any else self.name
        self.type = self.type

    def declare(self):
        def spelled(kind): return 'T' if kind == self.any else kind
        bodies = [name + (f' {{ {", ".join(f"{f}: {spelled(k)}" for f, k, _ in fields)} }}' if fields else '') for name, fields in self.variants]
        head = f'{"error" if self.form == "error" else "enum"} {self.name}{"(comptime T: Type)" if self.any else ""}'
        lines = [f'{head} {{ {", ".join(bodies)} }}', f'fn make{self.name}(kind: i32, n: i32) -> mem.Error!{self.type} {{']
        for i, (name, fields) in enumerate(self.variants):
            order = list(enumerate(fields))
            random.Random(f'{self.name}{i}').shuffle(order)  # evaluated in the order of the literal
            values = ', '.join(f'{f}: ' + KINDS[k][1].format(k=f'(n + {j})') for j, (f, k, _) in order)
            lines.append(f'    if kind == {i} {{ return {self.type}.{name}{f" {{ {values} }}" if fields else ""} }}')
        return '\n'.join([*lines, f'    return make{self.name}(0, n)', '}'])


class Way:
    """A function with one match over a value of the enum."""
    def __init__(self, rng, enum, index):
        self.rng, self.enum, self.name = rng, enum, f'go{enum.name}_{index}'
        self.mode = 'error' if enum.form == 'error' else rng.choice(('copy', 'fresh', 'borrow') if enum.form == 'copy' else ('move', 'move', 'fresh', 'borrow'))
        self.loop = self.mode in {'copy', 'borrow', 'fresh'} and rng.random() < .4
        variants = list(range(len(enum.variants)))
        rng.shuffle(variants)
        self.arms = []
        while variants:
            count = rng.choice((1, 2, 2, 3, 3, 4))
            self.arms.append(Arm(self, variants[:count]))
            del variants[:count]
        if self.loop and all(a.leave == 'continue' for a in self.arms): self.arms[0].leave = ''

    def text(self):
        e, borrow = self.enum, self.mode == 'borrow'
        arms = [line for arm in self.arms for line in arm.lines()]
        head = {'copy': 'match e {', 'error': 'match e {', 'move': 'match move e {', 'borrow': 'match borrow e {', 'fresh': f'match try make{e.name}(kind, n) {{'}[self.mode]
        body = [head, *indented(arms), '}']
        if self.loop: body = ['for _i in 0..2 {', *indented([*body, 'print("next")']), '}']
        if self.mode == 'error':
            get = f'fn get{self.name}(kind: i32, n: i32) -> {e.name}!i64 {{\n    fail make{e.name}(kind, n) catch return 1\n}}'
            return '\n'.join([get, f'fn {self.name}(kind: i32, n: i32) -> mem.Error!i32 {{', f'    let v = get{self.name}(kind, n) catch |e| {{',
                              *indented(indented([*body, 'return 3'])), '    }', '    return v as i32', '}'])
        if self.mode == 'fresh': return '\n'.join([f'fn {self.name}(kind: i32, n: i32) -> mem.Error!i32 {{', *indented([*body, 'return 3']), '}'])
        inner = f'fn on{self.name}(e: {"ref " if borrow else ""}{e.type}) -> i32 {{'
        call = [f'let e = try make{e.name}(kind, n)', f'let r = on{self.name}({"e" if self.mode != "move" else "move e"})', 'print("back")', 'return r']
        return '\n'.join([inner, *indented([*body, 'return 3']), '}', f'fn {self.name}(kind: i32, n: i32) -> mem.Error!i32 {{', *indented(call), '}'])

    def run(self, kind, n, out):
        """What the function prints, and the number it returns."""
        def fresh(): return [n + j for j in range(len(self.enum.variants[kind][1]))]
        fields = self.enum.variants[kind][1]
        arm, result = next(a for a in self.arms if kind in a.variants), 3
        for _ in range(2 if self.loop else 1):
            how = arm.run(kind, fresh(), out)
            if how == 'return':
                result = 4
                break
            if how == 'break': break
            if self.loop and how != 'continue': out.append('next')
        if self.mode == 'borrow':
            if any(k in OWNERS for _, k, _ in fields) or self.enum.form in {'owner', 'generic'}: drop(fields, fresh(), out)
        if self.mode in {'copy', 'borrow', 'move'}: out.append('back')
        return result


def drop(fields, numbers, out):
    """The owners of a value end in the reverse order of its fields."""
    for (_, kind, _), k in reversed(list(zip(fields, numbers))): ended(kind, k, out)


def ended(kind, k, out):
    if kind == 'Loud': out.append(f'drop {k}')
    if kind == 'Held': out.append(f'held {k} {k % 200}')


class Arm:
    def __init__(self, way, variants):
        self.way, self.variants, rng = way, variants, way.rng
        self.owning = way.mode in {'move', 'fresh'}
        common = [(n, k) for n, k in way.enum.shared if all(any(s == n for _, _, s in way.enum.variants[v][1]) for v in variants)]
        self.names = [(n, k) for n, k in common if rng.random() < .8]
        order = [s for _, _, s in way.enum.variants[variants[0]][1]]
        self.names.sort(key=lambda nk: order.index(nk[0]))  # declared in the field order of the first variant
        self.read = [nk for nk in self.names if rng.random() < .8]
        rng.shuffle(self.read)
        self.moved = [nk for nk in self.names if self.owning and nk[1] in OWNERS and rng.random() < .4]
        self.leave = rng.choice(['', '', 'return'] + (['break', 'continue'] if way.loop else []))

    def lines(self):
        patterns = []
        for v in self.variants:
            name, fields = self.way.enum.variants[v]
            bound = {n for n, _ in self.names}
            parts = [(f if f == s else f'{f}: {s}') if s in bound else f'{f}: _' for f, _, s in fields]
            self.way.rng.shuffle(parts)
            patterns.append(f'{self.way.enum.name}.{name}' + (f' {{ {", ".join(parts)} }}' if fields else ''))
        body = [f'defer {OWNERS[k][0]}({n})' for n, k in self.names if k in OWNERS and (n, k) not in self.moved]
        body += [f'print("{n}", {KINDS[k][2].format(x=n)})' for n, k in self.read]
        body += [f'{OWNERS[k][1]}(move {n})' for n, k in self.moved] or ['print("body")']
        if self.leave: body.append('return 4' if self.leave == 'return' else self.leave)
        return [f'{", ".join(patterns)} {{', *indented(body), '}']

    def run(self, kind, numbers, out):
        fields = self.way.enum.variants[kind][1]
        at = {s: k for (_, _, s), k in zip(fields, numbers) if s}
        bound = {n for n, _ in self.names}
        dropped = [(field, k) for field, k in zip(fields, numbers) if field[2] not in bound]
        # A payload of which the arm binds nothing stays in the matched value, which ends with the match. A single arm tests nothing,
        # so the value ends before its body.
        first = bool(self.names) or len(self.way.arms) == 1
        if self.owning and first and dropped: drop(*zip(*dropped), out)
        for n, k in self.read: out.append(f'{n} {KINDS[k][3](at[n])}')
        for n, k in self.moved:
            out.append(f'end {at[n]}' if k == 'Loud' else f'done 2 {at[n] % 200}')
            ended(k, at[n], out)
        if not self.moved: out.append('body')
        left = [(n, k) for n, k in self.names if k in OWNERS and (n, k) not in self.moved]
        for n, k in reversed(left): out.append(f'peek {at[n]}' if k == 'Loud' else f'look {at[n]} {at[n] % 200}')
        if self.owning:
            for n, k in reversed(left): ended(k, at[n], out)
            if not first: drop(fields, numbers, out)
        return self.leave


def indented(lines): return ['    ' + line for line in lines]


def generate(seed):
    """(source, output)."""
    rng = random.Random(f'arms:{seed}')
    parts, main, out = [PRELUDE, 'fn word(k: i32) -> Word {\n    if k % 3 == 0 { return Word.One }\n    if k % 3 == 1 { return Word.Two }\n    return Word.Three\n}'], [], []
    for index in range(ENUMS):
        enum = Enum(rng, index)
        parts.append(enum.declare())
        for w in range(WAYS):
            way = Way(rng, enum, w)
            parts.append(way.text())
            base = rng.randrange(900)
            main += [f'for kind in 0 as i32..{len(enum.variants)} {{', f'    print("{way.name}", kind)', f'    print({way.name}(kind, {base} + kind * 11) catch -1)', '}']
            for kind in range(len(enum.variants)):
                out.append(f'{way.name} {kind}')
                out.append(str(way.run(kind, base + kind * 11, out)))
    main.append('print(live_allocations())')
    return '\n'.join([*parts, 'fn main() {', *indented(main), '}', '']), ''.join(line + '\n' for line in [*out, '0'])


if __name__ == '__main__':
    raise SystemExit(number_programs.whole_programs(generate, __doc__))
