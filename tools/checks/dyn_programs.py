#!/usr/bin/env python3
"""Random programs about `dyn`, compared with a Python model.

    python3 tools/checks/dyn_programs.py --seeds 0:60
    python3 tools/checks/dyn_programs.py --seed 7 --show

The traits of a program form a diamond of readers and a chain of writers, with default
methods, several arguments and results of every kind that a slot takes: numbers, records,
errors with data and views. The types keep the two numbers that the methods use at different
places, beside fields of other sizes, inside another record, in a generic record or beside a
buffer that a Cleanup value owns. Views are made of names and fields, copied, passed on,
stored in records, returned, chosen at run time and converted to a supertrait.
"""
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import number_programs  # noqa: E402

PRELUDE = '''import "base:cleanup"
import "base:mem"
type P { a: i64, b: u8, c: i32 }
error Low { Odd { at: i32, on: bool }, Even = "even" }
fn bit(b: bool) -> i32 {
    if b { return 1 }
    return 0
}
fn show(e: Low) {
    match e {
        Low.Odd { at, on } { print("odd", at, on) }
        Low.Even { print("even") }
    }
}
'''
def small(k): return k % 251 if type(k) is int else f'(({k}) % 251)'


# type -> (written from a number k, read back as a number, the number that comes back)
KINDS = {
    **{ty: (spread.write, lambda x, spread=spread: f'({spread.read(x)})', spread.kept) for ty, spread in number_programs.SPREAD.items()},
    'i32': (lambda k: k, lambda x: x, lambda k: k),  # the methods that call each other pass the number itself
    'f32': (lambda k: f'({k}) as f32 * 0.5', lambda x: f'({x} * 2.0) as i32', lambda k: k),
    'f64': (lambda k: f'({k}) as f64 * 0.25', lambda x: f'({x} * 4.0) as i32', lambda k: k),
    'bool': (lambda k: f'({k}) % 2 == 0', lambda x: f'bit({x})', lambda k: 1 - k % 2),
    'P': (lambda k: f'P {{ a: ({k}) as i64 * 4294967297, b: {small(k)} as u8, c: {k} }}',
          lambda x: f'(({x}.a / 4294967297) as i32 + {x}.b as i32 + {x}.c)', lambda k: 2 * k + k % 251)}
PADS = {**{ty: '7' for ty in number_programs.WIDTH}, 'f64': '1.5', 'bool': 'true', 'P': 'P { a: 1, b: 2, c: 3 }'}


class Fail(Exception): pass


class Object:
    def __init__(self, kind, v, w): self.kind, self.v, self.w = kind, v, w


class Method:
    """f(self, args): result. `body(object, numbers)` of a type or of the default gives a number from 0 to 999."""
    def __init__(self, rng, trait, name, mutable, first):
        self.trait, self.name, self.mutable = trait, name, mutable
        self.args = ['i32'] if first else [rng.choice(list(KINDS)) for _ in range(rng.randint(0, 4))]
        self.result = 'i32' if first else rng.choice([*KINDS, *KINDS, 'void', 'fail i32', 'fail P', 'fail void', 'fail i64'] + ([] if mutable else ['ref', 'slice']))
        self.default = None

    def head(self):
        result = {'void': '', 'ref': ' -> ref i32', 'slice': ' -> []i32'}.get(self.result, ' -> ' + self.result.replace('fail ', 'Low!'))
        args = ''.join(f', x{i}: {ty}' for i, ty in enumerate(self.args))
        return f'    fn {self.name}(self: {"mut" if self.mutable else "ref"} Self{args}){result}'

    def full(self): return f'{self.trait.name}.{self.name}'


class Trait:
    def __init__(self, rng, name, parents, mutable):
        self.name, self.parents, self.mutable = name, parents, mutable
        self.methods = [Method(rng, self, f'm{i}', mutable and (i == 0 or rng.random() < .6), i == 0) for i in range(rng.randint(1, 3))]

    def every(self):
        """The methods of the trait and of all its supertraits."""
        found = [m for p in self.parents for m in p.every()] + self.methods
        return list(dict.fromkeys(found))

    def above(self): return list(dict.fromkeys([self, *(t for p in self.parents for t in p.above())]))


class Kind:
    """A type: the place of its two numbers, and what else is there."""
    def __init__(self, rng, name, form):
        self.name, self.form, self.owner = name, form, form == 'owner'
        fields = [('v', 'i32'), ('w', '[2]i32')] + [(f'p{i}', rng.choice(list(PADS))) for i in range(rng.randint(0, 3))]
        rng.shuffle(fields)
        self.fields, self.inner, self.spelled = fields, '', name
        if form == 'generic':
            self.pad = rng.choice(list(PADS))
            fields.insert(rng.randint(0, len(fields)), ('any', 'T'))
            self.spelled = f'{name}({self.pad})'
        if self.owner: fields.insert(rng.randint(0, len(fields)), ('data', 'Buffer(u8)'))
        if form == 'nested': self.inner = 'in.'
        self.bodies = {}

    def declare(self):
        fields = ', '.join(f'{name}: {ty}' for name, ty in self.fields)
        if self.form == 'nested': return f'type {self.name}In {{ {fields} }}\ntype {self.name} {{ first: u8, in: {self.name}In }}'
        lines = [f'type {self.name}{"(comptime T: Type)" if self.form == "generic" else ""} {{ {fields} }}']
        if self.owner:
            lines.append(f'impl cleanup.Cleanup for {self.name} {{ fn cleanup(self: mut Self) {{ print("drop", self.v, self.data[0]) }} }}')
        return '\n'.join(lines)

    def make(self, v, w):
        fields = ', '.join(f'{name}: ' + {'v': str(v), 'w': f'[2]i32 {{ 5, {w} }}', 'data': 'try buffer.fill(mut heap, 3, 4 as u8)', 'any': PADS.get(getattr(self, 'pad', None))}
                           .get(name, PADS.get(ty)) for name, ty in self.fields)
        return f'{self.name} {{ first: 1, in: {self.name}In {{ {fields} }} }}' if self.form == 'nested' else f'{self.spelled} {{ {fields} }}'


class Program:
    def __init__(self, seed):
        self.rng = r = random.Random(f'dyn:{seed}')
        root = Trait(r, 'Root', [], False)
        left, right = Trait(r, 'Left', [root], False), Trait(r, 'Right', [root], False)
        both = Trait(r, 'Both', r.sample([left, right], 2), False)
        pen = Trait(r, 'Pen', r.choice(([root], [left], [])), True)
        ink = Trait(r, 'Ink', r.choice(([pen], [pen, right], [right, pen])), True)
        single = Trait(r, 'Single', [], False)
        single.methods = single.methods[:1]
        self.readers, self.writers = [root, left, right, both, single], [pen, ink]
        self.traits = [*self.readers, *self.writers]
        self.kinds = [Kind(r, f'T{i}', form) for i, form in enumerate(('plain', 'plain', 'nested', 'generic', 'owner'))]
        self.names, self.steps, self.out = 0, [], []
        self.defaults()
        self.parts = [PRELUDE, *(k.declare() for k in self.kinds), *map(self.declare, self.traits)]
        for kind in self.kinds: self.parts += [self.implement(kind, t) for t in self.traits if not (kind.owner and t.mutable)]
        self.helpers()

    def fresh(self, prefix):
        self.names += 1
        return f'{prefix}{self.names}'

    # Methods.
    def body(self, method, v, w):
        """(lines, function(object, numbers) -> result number or None or Fail) with the fields v and w."""
        r, a, b, c = self.rng, *(self.rng.randint(1, 9) for _ in range(3))
        reads = [KINDS[ty][1](f'x{i}') for i, ty in enumerate(method.args)]
        weights = [r.randint(1, 9) for _ in reads]
        total = ' + '.join([f'{v} * {a}', f'{w} * {b}', *(f'{read} * {n}' for read, n in zip(reads, weights)), str(c)])

        def number(o, numbers): return (o.v * a + o.w * b + sum(n * m for n, m in zip(numbers, weights)) + c) % 1000
        lines, change = [], r.random() < .5
        if method.result == 'ref':
            pick = r.random() < .5
            return [f'return ref {v if pick else w}'], lambda o, n: o.v if pick else o.w
        if method.result == 'slice':
            return [f'return {w.removesuffix("[1]")}[1..2]'], lambda o, n: o.w
        lines = [f'let n = ({total}) % 1000']
        if method.mutable: lines += [f'{v} = n'] + ([f'{w} = ({w} + n) % 1000'] if change else [])

        def run(o, numbers):
            n = number(o, numbers)
            if method.mutable:
                o.v = n
                if change: o.w = (o.w + n) % 1000
            return self.result(method, n)
        return lines + self.give(method, 'n'), run

    def give(self, method, n):
        kind = method.result
        lines = []
        if kind.startswith('fail '):
            kind = kind[5:]
            lines = [f'if {n} % 5 == 1 {{ fail Low.Odd {{ on: {n} % 2 == 0, at: -{n} }} }}', f'if {n} % 5 == 2 {{ fail Low.Even }}']
        return lines + ([f'return {KINDS[kind][0](n)}'] if kind != 'void' else ['return'] if lines else [f'print("void", {n})'])

    def result(self, method, n):
        kind = method.result
        if kind.startswith('fail '):
            kind = kind[5:]
            if n % 5 == 1: raise Fail(f'odd {-n} {str(n % 2 == 0).lower()}')
            if n % 5 == 2: raise Fail('even')
            if kind == 'void': return None
        if kind == 'void':
            self.out.append(f'void {n}')
            return None
        return KINDS[kind][2](n)

    def defaults(self):
        """Some methods get a body that calls the first method of a trait above."""
        for trait in self.traits:
            for method in trait.methods[1:]:
                if self.rng.random() < .5 or method.result in {'ref', 'slice'}: continue
                targets = [t for t in trait.above() if method.mutable or not t.mutable]
                if not targets: continue
                target = self.rng.choice(targets).methods[0]
                reads = [KINDS[ty][1](f'x{i}') for i, ty in enumerate(method.args)]
                k = self.rng.randrange(100)
                text = ' + '.join([*reads, str(k)])

                def run(o, numbers, target=target, k=k, method=method):
                    return self.result(method, (self.run(o, target, [(sum(numbers) + k) % 1000]) * 3 + k) % 1000)
                me = 'mut self' if target.mutable else 'self'
                method.default = [f'let m = ({text}) % 1000', f'let n = ({target.full()}({me}, m) * 3 + {k}) % 1000', *self.give(method, 'n')], run

    def run(self, o, method, numbers): return (o.kind.bodies.get(method) or method.default[1])(o, numbers)

    def declare(self, trait):
        lines = [f'trait {trait.name}{": " if trait.parents else ""}{" + ".join(p.name for p in trait.parents)} {{']
        for m in trait.methods:
            lines += [m.head() + ' {', *('        ' + line for line in m.default[0]), '    }'] if m.default else [m.head()]
        return '\n'.join([*lines, '}'])

    def implement(self, kind, trait):
        head = f'impl(comptime T: Type) {trait.name} for {kind.name}(T)' if kind.form == 'generic' else f'impl {trait.name} for {kind.name}'
        lines = [f'{head} {{']
        for m in trait.methods:
            if m.default and self.rng.random() < .6: continue
            body, kind.bodies[m] = self.body(m, f'self.{kind.inner}v', f'self.{kind.inner}w[1]')
            lines += [m.head() + ' {', *('        ' + line for line in body), '    }']
        return '\n'.join([*lines, '}'])

    # Calls. Every argument is a name, so that the rules for exclusive views hold.
    def call(self, method, view, numbers, mutable=False):
        """The lines that call a method through a view and print what it gives."""
        lines, names = [], []
        for number, ty in zip(numbers, method.args):
            names.append(self.fresh('a'))
            lines.append(f'let {names[-1]}: {ty} = {KINDS[ty][0](number)}')
        call = f'{method.full()}({", ".join([("mut " if method.mutable else "") + view, *names])})'
        name, kind = self.fresh('r'), method.result
        if kind in {'void', 'fail void'}: return [*lines, call + (' catch |e| { show(e) }' if kind != 'void' else '')]
        if kind.startswith('fail '):
            # A failure ends the function of the step, after it was shown.
            return [*lines, f'let {name} = {call} catch |e| {{', '    show(e)', '    return', '}', f'print("{method.full()}", {KINDS[kind[5:]][1](name)})']
        read = name if kind == 'ref' else f'{name}[0]' if kind == 'slice' else KINDS[kind][1](name)
        return [*lines, f'let {name} = {call}', f'print("{method.full()}", {read})']

    def act(self, method, numbers):
        """What the lines of `call` do to an object; True if they return."""
        numbers = [KINDS[ty][2](n) for n, ty in zip(numbers, method.args)]

        def do(o):
            try: got = self.run(o, method, numbers)
            except Fail as why:
                self.out.append(str(why))
                return method.result != 'fail void'
            if got is not None: self.out.append(f'{method.full()} {got}')
            return False
        return do

    def calls(self, trait, view, count):
        lines, acts = [], []
        for _ in range(count):
            method = self.rng.choice(trait.every())
            numbers = [self.rng.randrange(1000) for _ in method.args]
            lines += self.call(method, view, numbers)
            acts.append(self.act(method, numbers))
        return lines, acts

    def helpers(self):
        """Functions that take, pass on, store, choose and return views."""
        r, self.uses = self.rng, {}
        for trait in self.traits:
            how = 'mut' if trait.mutable else 'ref'
            forms = []
            for i in range(2):
                lines, acts = self.calls(trait, 'v', r.randint(1, 3))
                name = f'use_{trait.name.lower()}{i}'
                self.parts.append('\n'.join([f'fn {name}(v: {how} dyn {trait.name}) {{', *indented(lines), '}']))
                forms.append((name, acts))
            self.uses[trait] = forms
            lend = 'mut v' if trait.mutable else 'v'
            self.parts.append(f'fn relay_{trait.name.lower()}(v: {how} dyn {trait.name}) {{\n    {forms[0][0]}({lend})\n    {forms[1][0]}({lend})\n}}')
            self.parts.append(f'type Slot{trait.name} {{ tag: u8, item: {how} dyn {trait.name}, n: i32 }}')
            if trait.mutable: continue
            self.parts.append(f'fn same_{trait.name.lower()}(v: ref dyn {trait.name}, w: ref dyn {trait.name}, n: i32) -> ref dyn {trait.name} {{\n'
                              '    if n % 3 == 0 { return w }\n    return v\n}')
        self.choices = {}
        for trait in self.readers:
            one, two = r.sample(self.kinds, 2)
            name = f'choose_{trait.name.lower()}'
            self.parts.append(f'fn {name}(x: ref {one.spelled}, y: ref {two.spelled}, n: i32) -> ref dyn {trait.name} {{\n'
                              f'    if n % 2 == 0 {{ return dyn({trait.name}, ref x) }}\n    return dyn({trait.name}, ref y)\n}}')
            self.choices[trait] = (name, one, two)
        self.lends = {}
        for trait in self.writers:
            kind = r.choice(self.kinds[:4])
            name = f'lend_{trait.name.lower()}'
            self.parts.append(f'fn {name}(x: mut {kind.spelled}) -> mut dyn {trait.name} {{ return dyn({trait.name}, mut x) }}')
            self.lends[trait] = (name, kind)

    # Steps: functions with the objects as parameters, so that each view ends with its step.
    def step(self, objects):
        """Calls that use views; `objects` is [(name, object)] with one of each type."""
        r, lines, held = self.rng, [], dict(objects)
        by = {o.kind: name for name, o in objects}
        exclusive = r.random() < .4
        trait = r.choice(self.writers if exclusive else self.readers)
        name = self.fresh('step')
        head = f'fn {name}({", ".join(f"{n}: {'ref' if o.kind.owner else 'mut'} {o.kind.spelled}" for n, o in objects)}) {{'
        actions, late = [], []
        if exclusive:
            helper, kind = self.lends[trait]
            form = r.choice(('local', 'lent', 'slot', 'two', 'given', 'defer'))
            who = by[kind] if form == 'lent' else r.choice([n for n, o in objects if not o.kind.owner])
            o, v = held[who], self.fresh('v')
            uses = r.choice(self.uses[trait])
            relay = f'relay_{trait.name.lower()}', self.uses[trait][0][1], self.uses[trait][1][1]
            if form == 'given':
                lines.append(f'{relay[0]}(dyn({trait.name}, mut {who}))')
                actions += [(o, relay[1]), (o, relay[2])]
            elif form == 'two':
                other = r.choice([n for n, x in objects if not x.kind.owner and n != who])
                w = self.fresh('v')
                lines += [f'let {v}: mut dyn {trait.name} = dyn({trait.name}, mut {who})', f'let {w}: mut dyn {trait.name} = dyn({trait.name}, mut {other})']
                for _ in range(2):
                    for view, target in ((v, o), (w, held[other])):
                        text, acts = self.calls(trait, view, 1)
                        lines += text
                        actions.append((target, acts))
                lines += [f'{relay[0]}(mut {w})', f'{uses[0]}(mut {v})']
                actions += [(held[other], relay[1]), (held[other], relay[2]), (o, uses[1])]
            else:
                view = v
                if form == 'slot':
                    lines.append(f'let {v} = Slot{trait.name} {{ tag: 3, item: dyn({trait.name}, mut {who}), n: 5 }}')
                    view = f'{v}.item'
                else: lines.append(f'let {v}: mut dyn {trait.name} = ' + (f'{helper}(mut {who})' if form == 'lent' else f'dyn({trait.name}, mut {who})'))
                if form == 'defer':
                    lines.append(f'defer {relay[0]}(mut {view})')
                    late += [(o, relay[1]), (o, relay[2])]
                text, acts = self.calls(trait, view, r.randint(1, 3))
                lines += [*text, f'{uses[0]}(mut {view})']
                actions += [(o, acts), (o, uses[1])]
        else:
            form = r.choice(('local', 'choose', 'slot', 'same', 'up', 'given', 'defer'))
            who = r.choice(list(held))
            o, v = held[who], self.fresh('v')
            uses = r.choice(self.uses[trait])
            relay = f'relay_{trait.name.lower()}', self.uses[trait][0][1], self.uses[trait][1][1]
            make = f'dyn({trait.name}, ref {who})'
            view = v
            if form == 'choose':
                helper, one, two = self.choices[trait]
                n = r.randrange(1000)
                make, o = f'{helper}({by[one]}, {by[two]}, {n})', held[by[two if n % 2 else one]]
            if form == 'same':
                other, a, b, n = r.choice(list(held)), self.fresh('v'), self.fresh('v'), r.randrange(1000)
                lines += [f'let {a}: ref dyn {trait.name} = {make}', f'let {b}: ref dyn {trait.name} = dyn({trait.name}, ref {other})']
                make = f'same_{trait.name.lower()}({a}, {b}, {n})'
                if n % 3 == 0: o = held[other]
            if form == 'slot':
                lines += [f'let {v}s = Slot{trait.name} {{ tag: 3, item: {make}, n: 5 }}', f'let {v}t = {v}s']
                view = r.choice((f'{v}s.item', f'{v}t.item', v))
                if view == v: lines.append(f'let {v}: ref dyn {trait.name} = {v}t.item')
            else: lines.append(f'let {v}: ref dyn {trait.name} = {make}')
            if form == 'defer':
                lines.append(f'defer {relay[0]}({view})')
                late += [(o, relay[1]), (o, relay[2])]
            text, acts = self.calls(trait, view, r.randint(1, 3))
            lines += text
            actions.append((o, acts))
            above = r.choice(trait.above())
            uses = r.choice(self.uses[above])
            lines.append(f'{uses[0]}({view})')
            actions.append((o, uses[1]))
            if form == 'given':
                lines.append(f'relay_{above.name.lower()}(dyn({above.name}, ref {who}))')
                actions += [(o, form[1]) for form in self.uses[above]]
        self.parts.append('\n'.join([head, *indented(lines), '}']))
        for o, acts in actions:
            # Only a failure of a call that stands in the step itself ends it.
            if self.perform(o, acts) and not any(acts is form[1] for forms in self.uses.values() for form in forms): break
        for o, acts in late: self.perform(o, acts)
        return name

    def perform(self, o, acts): return any(act(o) for act in acts)

    def build(self):
        r, main = self.rng, []
        for _ in range(3):
            objects = []
            for kind in self.kinds:
                o = Object(kind, r.randrange(1000), r.randrange(1000))
                objects.append((self.fresh('o'), o))
                main.append(f'mut {objects[-1][0]} = {kind.make(o.v, o.w)}' if not kind.owner else f'let {objects[-1][0]} = {kind.make(o.v, o.w)}')
            for _ in range(10):
                self.out.append('step')
                step = self.step([(f'x{i}', o) for i, (_, o) in enumerate(objects)])
                main += ['print("step")', f'{step}({", ".join(("" if o.kind.owner else "mut ") + n for n, o in objects)})']
            for name, o in objects:
                main.append(f'print({name}.{o.kind.inner}v, {name}.{o.kind.inner}w[1])')
                self.out.append(f'{o.v} {o.w}')
                if o.kind.owner: self.out.append(f'drop {o.v} 4')  # after the last statement that uses it
        source = '\n'.join([*self.parts, 'fn main() -> mem.Error!void {', '    mut heap = system_allocator()', *indented(main), '}', ''])
        return source, self.out


def indented(lines): return ['    ' + line for line in lines]


def generate(seed):
    """(source, output)."""
    source, output = Program(seed).build()
    return source, ''.join(line + '\n' for line in output)


if __name__ == '__main__':
    raise SystemExit(number_programs.whole_programs(generate, __doc__))
