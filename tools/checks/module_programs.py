#!/usr/bin/env python3
"""Random programs about function values that cross modules, compared with a Python model.

    python3 tools/checks/module_programs.py --seeds 0:60
    python3 tools/checks/module_programs.py --seed 7 --show

Three modules and the entry declare functions, types and locals under a few names, so a name
means something else in each of them. Function values come from constants, tables, records,
results and arguments of other modules, closures cross a module as `ref fn` and as `own fn`,
and generic functions are specialised for the functions of a module that they do not see.
"""
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import number_programs  # noqa: E402

NAMES = ('step', 'apply', 'f', 'g', 'run', 'pick', 'value', 'twice', 'next', 'kept', 'all', 'closure_1')
MODULES = ('one', 'two', 'three', 'main')
PRIME = 9973


class Function:
    """fn name(x: i64) -> i64: `call` is its model, `by` the text of its body."""
    def __init__(self, name, body, call, public): self.name, self.body, self.call, self.public = name, body, call, public


class Module:
    def __init__(self, rng, name, before):
        self.rng, self.name, self.before, self.count = rng, name, before, 0
        self.taken, self.functions, self.imports, self.parts = set(), {}, {}, []
        # Names that this module sees: name -> model.
        self.seen = {}
        for other in before:
            public = [f for f in other.functions.values() if f.public and f.name not in self.seen]
            chosen = [f for f in public if rng.random() < .6]
            extra = [n for n in (f'P_{other.name}', f'made_{other.name}', f'table_{other.name}', f'use_{other.name}', f'over_{other.name}', f'keep_{other.name}', f'hold_{other.name}', f'call_{other.name}')]
            self.imports[other.name] = [f.name for f in chosen] + extra
            self.seen.update({f.name: f.call for f in chosen})
        free = [n for n in NAMES if n not in self.seen]
        rng.shuffle(free)
        own = free[:rng.randint(2, 4)]
        # A local may not have a name that its module declares or imports; it may have one of another module.
        self.local = free[len(own):] + ['x', 'y']
        for name in own: self.function(name)
        if name != 'main': self.offer()

    def fresh(self, prefix):
        self.count += 1
        return f'{prefix}{self.count}'

    def linear(self, x):
        a, b = self.rng.randint(2, 9), self.rng.randint(1, 999)
        return f'({x} * {a} + {b}) % {PRIME}', lambda n: (n * a + b) % PRIME

    def function(self, name):
        """A function, whose locals and parameters may have the names of functions of other modules."""
        r, x = self.rng, self.rng.choice(self.local)
        text, model = self.linear(x)
        if self.seen and r.random() < .6:
            inner, call = r.choice(list(self.seen.items()))
            body, own = [f'return {inner}({text})'], model
            model = lambda n, call=call, own=own: call(own(n))
        else: body = [f'return {text}']
        public = r.random() < .7
        self.seen[name] = model
        self.functions[name] = Function(name, body, model, public)
        self.parts.append(f'{"pub " if public else ""}fn {name}({x}: i64) -> i64 {{ {body[0]} }}')

    def some(self): return self.rng.choice(list(self.seen.items()))

    def offer(self):
        """What the other modules use: under names that hold the name of the module."""
        r, m = self.rng, self.name
        self.table = [self.some() for _ in range(3)]
        self.record = self.some(), self.some()
        self.over_with = self.some()
        k = r.randint(1, 99)
        self.k = k
        first, second = r.sample(self.local, 2)
        self.parts += [
            f'pub type P_{m} {{ first: fn(i64) -> i64, n: i64, second: fn(i64) -> i64 }}',
            f'pub fn made_{m}(n: i64) -> P_{m} {{ return P_{m} {{ second: {self.record[1][0]}, n: n + {k}, first: {self.record[0][0]} }} }}',
            f'pub fn table_{m}(at: usize) -> fn(i64) -> i64 {{\n    let three = [3]fn(i64) -> i64 {{ {", ".join(n for n, _ in self.table)} }}\n    return three[at]\n}}',
            # The parameters hide functions of this or of another module.
            f'pub fn use_{m}({first}: fn(i64) -> i64, {second}: i64) -> i64 {{ return {first}({first}({second}) + {k}) % {PRIME} }}',
            f'pub fn over_{m}({first}: ref fn(i64) -> i64, {second}: i64) -> i64 {{\n    let held = {self.over_with[0]}\n    return ({first}({second}) * 3 + held({second}) + {first}({k})) % {PRIME}\n}}',
            f'pub fn keep_{m}(comptime T: Type, {first}: ref fn(T) -> i64, {second}: T) -> i64 {{ return over_{m}(fn [](n: i64) -> i64 {{ return (n + {k}) % {PRIME} }}, {first}({second})) }}',
            f'pub fn hold_{m}(space: mut Arena, {second}: i64) -> mem.Error!own fn(i64) -> i64 {{\n'
            f'    let held = {self.over_with[0]}\n    return closure_in(mut space, fn [copy {second}, copy held](n: i64) -> i64 {{ return (held(n) + {second} + {k}) % {PRIME} }})\n}}',
            f'pub fn call_{m}({first}: ref own fn(i64) -> i64, {second}: i64) -> i64 {{ return ({first}({second}) + {first}({k})) % {PRIME} }}']

    def model(self, what, f, n):
        k, over = self.k, self.over_with[1]
        if what == 'use': return f((f(n) + k)) % PRIME
        if what == 'over': return (f(n) * 3 + over(n) + f(k)) % PRIME
        if what == 'keep': return self.model('over', lambda x: (x + k) % PRIME, f(n))
        return (f(n) + f(k)) % PRIME

    def text(self):
        lines = ['import "base:mem"', *(f'import {m}.{{{", ".join(names)}}}' for m, names in self.imports.items() if names)]
        return '\n'.join([*lines, *self.parts, ''])


class Entry(Module):
    """main: calls through values of every module."""
    def __init__(self, rng, before):
        super().__init__(rng, 'main', before)
        self.parts.insert(0, 'error E { include mem.Error, include mem.ArenaError }')
        self.out = []

    def value(self, lines):
        """(text, model) of a function value; the lines before it may bind it to a local."""
        r, module = self.rng, self.rng.choice(self.before)
        form = r.choice(('name', 'table', 'record', 'local', 'array'))
        if form == 'name': return self.some()
        if form == 'table':
            at = r.randrange(3)
            return f'table_{module.name}({at})', module.table[at][1]
        name = r.choice([n for n in self.local if n not in self.locals] or [self.fresh('v')])
        self.locals.add(name)
        if form == 'record':
            which = r.randrange(2)
            held = self.fresh('r')
            lines += [f'let {held} = made_{module.name}({r.randrange(99)})', f'let {name} = {held}.{("first", "second")[which]}']
            return name, module.record[which][1]
        if form == 'local':
            text, model = self.some()
            lines.append(f'let {name} = {text}')
            return name, model
        picked, at, held = [self.some() for _ in range(3)], r.randrange(3), self.fresh('a')
        lines += [f'let {held} = [3]fn(i64) -> i64 {{ {", ".join(n for n, _ in picked)} }}', f'mut i{held} = 0 as usize', f'while i{held} < {at} {{ i{held} += 1 }}', f'let {name} = {held}[i{held}]']
        return name, picked[at][1]

    def closure(self, lines, typed=True):
        r, name = self.rng, self.fresh('c')
        inner, call = self.value(lines)
        k = r.randrange(500)
        lines.append(f'mut {name}: i64 = {k}')
        how, held = r.choice(('copy', 'ref')), self.fresh('q')
        lines.append(f'let {held} = {inner}')
        return f'fn [{how} {name}, copy {held}](n: i64) -> i64 {{ return ({held}(n) + {name}) % {PRIME} }}', lambda n: (call(n) + k) % PRIME

    def step(self):
        r, lines, module, n = self.rng, [], self.rng.choice(self.before), self.rng.randrange(900)
        self.locals = set()
        what = r.choice(('call', 'use', 'use', 'over', 'over', 'keep', 'keep', 'own', 'own', 'generic'))
        if what in {'call', 'use'}:
            text, model = self.value(lines)
            if what == 'call':
                held = self.fresh('q')
                lines += [f'let {held} = {text}', f'print({held}({n}))']
                result = model(n)
            else:
                lines.append(f'print(use_{module.name}({text}, {n}))')
                result = module.model('use', model, n)
        elif what in {'over', 'keep'}:
            text, model = self.closure(lines) if r.random() < .6 else self.some()
            lines.append(f'print({what}_{module.name}({text}, {n}))')
            result = module.model(what, model, n)
        elif what == 'generic':
            k = r.randrange(99)
            text, model = self.value(lines)
            held = self.fresh('q')
            lines += [f'let {held} = {text}', f'print(keep_{module.name}(u8, fn [copy {held}](n: u8) -> i64 {{ return {held}(n as i64) }}, {k}))']
            result = module.model('keep', model, k)
        else:
            maker, held, m = r.choice(self.before), self.fresh('o'), r.randrange(900)
            if r.random() < .5:
                lines.append(f'let {held} = try hold_{maker.name}(mut space, {m})')
                model = lambda x: (maker.over_with[1](x) + m + maker.k) % PRIME
            else:
                text, model = self.closure(lines)
                lines.append(f'let {held} = try closure_in(mut space, {text.replace("[ref", "[copy")})')
            lines.append(f'print(call_{module.name}({held}, {n}), {held}({n}))')
            result = f'{module.model("call", model, n)} {model(n)}'
        self.out.append(str(result))
        return lines

    def build(self):
        calls = []
        for i in range(24):
            self.parts.append('\n'.join([f'fn part_{i}() -> E!void {{', '    mut heap = system_allocator()', '    mut space = try arena(mut heap, 4096)',
                                         '    assert(arena_remaining(mut space) > 0)', *('    ' + line for line in self.step()), '}']))
            calls.append(f'    try part_{i}()')
        self.parts.append('\n'.join(['fn main() -> E!void {', *calls, '}']))
        return self.text(), self.out


def generate(seed):
    """(source, output); the modules follow the entry, each after its name (number_programs.modules_of)."""
    rng, modules = random.Random(f'modules:{seed}'), []
    for name in MODULES[:3]: modules.append(Module(rng, name, modules[:]))
    entry, output = Entry(rng, modules).build()
    return '\n//// '.join([entry, *(f'{m.name}.crk\n{m.text()}' for m in modules)]), ''.join(line + '\n' for line in output)


if __name__ == '__main__':
    raise SystemExit(number_programs.whole_programs(generate, __doc__))
