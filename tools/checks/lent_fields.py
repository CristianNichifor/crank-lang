#!/usr/bin/env python3
"""Random programs that lend fields of records with references as `mut`, against a model that poisons references.

    python3 tools/checks/lent_fields.py --seeds 0:20
    python3 tools/checks/lent_fields.py --seed 7

A record S owns buffers, a buffer of records and an enum, and has reference fields; N holds an S. Calls lend fields
of these, elements, what references show and whole records together, some as `mut`, some written by an inner call.
Around them are local references, closures, tasks, loops, match arms, deferred calls, moves into a field and new
values for one. field_arguments.py asks whether fields apart are accepted; this one asks only what must be refused.

The model has the storages as a tree. A write poisons every reference to what it touches, to a part of it or to
something around it, except the ones it goes through. A program that uses a poisoned reference is unsafe.
"""
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import batches  # noqa: E402

CASES = 16  # of a seed
ALLOWED = {'E122', 'E160', 'E304', 'E714'}  # beside the codes of borrowing: a move, or a form that takes no such place

# A type by a short code, its text and its fields; '&' marks a field that is a reference.
TEXT = {'O': 'O', 'W': 'W', 'S': 'S', 'N': 'N', 'I': 'I', 'u': 'u64', 'Bu': 'Buffer(u8)', 'BO': 'Buffer(O)', 'V': '[]u8', '8': 'u8', 'E': 'En'}
FIELDS = {'O': {'n': 'u', 'b': 'Bu'}, 'W': {'o': 'O', 'k': 'u', 'it': 'BO', 'e': 'E'},
          'S': {'w': 'W', 'env': '&O', 'at': 'u', 'ix': '&u', 'el': '&8', 'v': 'V', 'x': 'O'}, 'I': {'r': '&O', 'k': 'u'},
          'N': {'s': 'S', 'own': 'O', 'i': 'I', 'er': '&O'}}
PRELUDE = '''import "base:mem"
error Error { include mem.Error, include task.Error, No }
type O { n: u64, b: Buffer(u8) }
enum En { A(u64), B(O) }
type W { o: O, k: u64, it: Buffer(O), e: En }
type S { w: W, env: ref O, at: u64, ix: ref u64, el: ref u8, v: []u8, x: O }
type I { r: ref O, k: u64 }
type N { s: S, own: O, i: I, er: ref O }
fn mo(i: u8) -> Error!O { mut h = system_allocator() return O { n: i as u64, b: try buffer.fill(mut h, 3, i) } }
fn mw(i: u8) -> Error!W { mut h = system_allocator() mut it = try buffer.reserve(O, mut h, 2) try buffer.push(mut it, try mo(i + 1)) try buffer.push(mut it, try mo(i + 2)) return W { o: try mo(i), k: i as u64, it: move it, e: En.B(try mo(i + 3)) } }
fn ms(i: u8, o: ref O, ix: ref u64, el: ref u8, v: []u8) -> Error!S { return S { w: try mw(i), env: ref o, at: 1, ix: ref ix, el: ref el, v, x: try mo(i + 4) } }
fn mi(o: ref O) -> I { return I { r: ref o, k: 5 } }
fn sum(v: []u8) -> u64 { mut s: u64 = 0 for x in v { s += x as u64 } return s }
fn r_Bu(b: ref Buffer(u8)) -> u64 { return sum(view(b)) }
fn r_V(v: []u8) -> u64 { return sum(v) }
fn r_u(n: ref u64) -> u64 { return n + 0 }
fn r_8(n: ref u8) -> u64 { return n as u64 }
fn r_O(o: ref O) -> u64 { return sum(view(o.b)) + o.n }
fn r_BO(b: ref Buffer(O)) -> u64 { mut s: u64 = 0 for x in b { s += r_O(x) } return s }
fn r_E(e: ref En) -> u64 { match borrow e { En.A(x) { return x } En.B(o) { return r_O(o) } } }
fn r_W(w: ref W) -> u64 { return r_O(w.o) + w.k + r_BO(w.it) + r_E(w.e) }
fn r_I(i: ref I) -> u64 { return r_O(i.r) + i.k }
fn r_S(s: ref S) -> u64 { return r_W(s.w) + r_O(s.env) + s.at + s.ix + s.el as u64 + sum(s.v) + r_O(s.x) }
fn r_N(n: ref N) -> u64 { return r_S(n.s) + r_O(n.own) + r_I(n.i) + r_O(n.er) }
fn w_u(n: mut u64) -> u64 { n += 1 return 1 }
fn w_Bu(b: mut Buffer(u8)) -> u64 { for _ in 0..40 { buffer.push(mut b, 200) catch return 0 } return 2 }
fn w_O(o: mut O) -> u64 { o.n += 1 return w_Bu(mut o.b) }
fn w_BO(b: mut Buffer(O)) -> u64 { for _ in 0..5 { let o = mo(7) catch |e| { return 0 } buffer.push(mut b, move o) catch return 0 } return 3 }
fn w_W(w: mut W) -> u64 { w.k += 1 w.e = En.A(4) let a = w_BO(mut w.it) return a + w_O(mut w.o) }
fn w_I(i: mut I) -> u64 { i.k += 1 return 4 }
fn w_S(s: mut S) -> u64 { s.at += 1 let a = w_W(mut s.w) return a + w_O(mut s.x) }
fn w_N(n: mut N) -> u64 { let a = w_S(mut n.s) let b = w_O(mut n.own) return a + b + w_I(mut n.i) }
fn pk(a: ref O, b: ref O, c: bool) -> ref O { if c { return ref a } return ref b }
fn bof(o: ref O) -> []u8 { return view(o.b) }
fn nof(o: ref O) -> ref u64 { return ref o.n }
fn env(s: ref S) -> ref O { return s.env }
fn xof(s: ref S) -> ref O { return ref s.x }
fn sv(s: ref S) -> []u8 { return s.v }
fn wcl(a: mut O, f: ref fn() -> u64) { let z = w_O(mut a) print(f(), r_O(a)) }
fn fcl(f: ref fn() -> u64, a: mut O) { print(f()) let z = w_O(mut a) print(f(), r_O(a)) }
fn rcl(a: ref O, f: ref fn() -> u64) { let z = f() print(r_O(a), z) }
'''


class Stale(Exception): pass


class Skip(Exception): """The program has no meaning in the model, such as a name that was moved or is not declared."""


class Storage:
    """A value of a type: a number, or fields by name. The elements of a buffer have the names '0', '1'.."""

    def __init__(self, ty, value=0, **fields): self.ty, self.value, self.fields, self.moved = ty, value, fields, False

    def inside(self):
        """This storage and all that it owns; not what its references show."""
        yield self
        for held in self.fields.values():
            if isinstance(held, Storage): yield from held.inside()


class Reference:
    def __init__(self, to, through=()): self.to, self.through, self.poisoned = to, through, False

    def use(self):
        if self.poisoned or any(reference.poisoned for reference in self.through): raise Stale
        return self.to


def number(value, ty='u'): return Storage(ty, value)


def owner(i): return Storage('O', n=number(i), b=Storage('Bu', **{str(at): number(i, '8') for at in range(3)}))


def work(i): return Storage('W', o=owner(i), k=number(i), it=Storage('BO', **{'0': owner(i + 1), '1': owner(i + 2)}), e=Storage('E', p=owner(i + 3)))


def total(value):
    """What r_T of the prelude returns."""
    if isinstance(value, Reference): return total(value.use())
    if value.moved: raise Skip
    return sum(map(total, value.fields.values())) if value.fields or value.ty in FIELDS else value.value


# Places are (name, step..), a step the name of a field or an element, or ('index', place of a number).
# Expressions of references: ('place', p), ('pick', a, b, whether a), ('view', a, direct) of the bytes of an O, ('nof', a),
# ('env', a), ('sv', a), ('xof', a) and ('mi', a), each with its type at the end. Arguments of a call: ('mut', p, ty),
# ('written', p, ty), an inner call that writes the place, and ('ref', expression, ty).
# Statements: see Model.step.

class Model:
    def __init__(self, program):
        self.output, self.references = [], []
        self.run({}, program)

    def reference(self, to, through=()):
        self.references.append(Reference(to, tuple(through)))
        return self.references[-1]

    def touch(self, storage, through=()):
        """Poisons the other references into the storage, or to something around it."""
        parts = set(map(id, storage.inside()))
        for reference in self.references:
            if not reference.poisoned and reference not in through and (id(reference.to) in parts or any(part is storage for part in reference.to.inside())):
                reference.poisoned = True

    def write(self, storage, through):
        """What w_T of the prelude does and returns."""
        self.touch(storage, through)
        fields, count = storage.fields, len(storage.fields)
        if storage.ty == 'u':
            storage.value += 1
            return 1
        if storage.ty == 'Bu':
            fields.update({str(count + at): number(200, '8') for at in range(40)})
            return 2
        if storage.ty == 'BO':
            fields.update({str(count + at): owner(7) for at in range(5)})
            return 3
        if storage.ty == 'W': fields['e'].fields['p'] = number(4)
        counted, written = {'O': ('n', 'b'), 'W': ('k', 'it', 'o'), 'S': ('at', 'w', 'x'), 'I': ('k',), 'N': (None, 's', 'own', 'i')}[storage.ty], 0
        if counted[0]: fields[counted[0]].value += 1
        if storage.ty == 'I': return 4
        for name in counted[1:]: written += self.write(fields[name], through)
        return written

    def place(self, names, place):
        """(the storage, the references on the way)."""
        if place[0] not in names: raise Skip
        at, through, steps = names[place[0]], [], list(place[1:])
        while True:
            while isinstance(at, Reference):
                at.use()
                through += [at, *at.through]
                at = at.to
            if at.moved: raise Skip
            if not steps: return at, through
            step = steps.pop(0)
            if isinstance(step, tuple): step = str(self.place(names, step[1])[0].value % 2)
            if step not in at.fields: raise Skip
            at = at.fields[step]

    def shown(self, names, expression):
        form, first, *more = expression
        if form == 'place': return self.reference(self.place(names, first)[0])
        held = self.shown(names, first)
        if form == 'pick':
            other = self.shown(names, more[0])
            return self.reference((held if more[1] else other).use())
        held = held.use()
        if form != 'mi': held = held.fields[{'view': 'b', 'nof': 'n', 'xof': 'x', 'env': 'env', 'sv': 'v'}[form]]
        return self.reference(held.use() if isinstance(held, Reference) else held)

    def made(self, names, record):
        form, *a = record
        if form == 'O': return owner(a[0])
        if form == 'I': return Storage('I', r=self.shown(names, a[0]), k=number(5))
        if form == 'S':
            env, ix, el, v = [self.shown(names, shown) for shown in a[1:]]
            for reference in (env, ix, el, v): reference.use()
            return Storage('S', w=work(a[0]), env=env, at=number(1), ix=ix, el=el, v=v, x=owner(a[0] + 4))
        s, own, er, r = a  # N: the names of an S and perhaps of an O move in
        er, i = self.shown(names, er), self.made(names, ('I', r))
        made = Storage('N', s=self.moved(names, s), own=self.moved(names, own) if isinstance(own, str) else owner(own), i=i, er=er)
        er.use()
        i.fields['r'].use()
        return made

    def moved(self, names, name):
        old = names.get(name)
        if not isinstance(old, Storage) or old.moved: raise Skip
        self.touch(old)
        new = Storage(old.ty, old.value, **old.fields)
        old.moved, old.fields = True, {}
        return new

    def lent(self, names, arguments):
        """A reference for each argument, or the result of an inner call."""
        lent = []
        for kind, shown, _ in arguments:
            if kind == 'ref': lent.append(self.shown(names, shown))
            else:
                storage, through = self.place(names, shown)
                if kind == 'mut':
                    self.touch(storage, through)
                    lent.append(self.reference(storage, through))
                else:  # an earlier `mut` argument is the address of a named place, which this call may write
                    earlier = [reference for reference, (of, place, _) in zip(lent, arguments) if of == 'mut' and not indexed(place)]
                    lent.append(self.write(storage, (*through, *earlier)))
        return lent

    def write_through(self, reference): return self.write(reference.use(), (reference, *reference.through))

    def say(self, *values): self.output.append(' '.join(map(str, values)))

    def run(self, names, body):
        late = []
        for statement in body: self.step(names, statement, late)
        for statement in reversed(late): self.step(names, statement, late)

    def inner(self, names, body, **more):
        """A block: what it declares ends with it."""
        inside = {**names, **more}
        self.run(inside, body)
        for name in names: names[name] = inside[name]

    def step(self, names, statement, late):
        form, *a = statement
        if form == 'let': names[a[0]] = self.made(names, a[1])
        elif form == 'ref': names[a[0]] = self.shown(names, a[1])
        elif form == 'write': self.write(*self.place(names, a[0]))
        elif form == 'show': self.say(total(self.shown(names, a[0])))
        elif form == 'call':  # the helper writes or reads its parameters in the order of a[1], then reads them all
            lent = self.lent(names, a[0])
            for at in a[1]:
                if a[0][at][0] == 'mut': self.write_through(lent[at])
                else: self.say(self.read(lent[at]))
            for each in lent: self.say(self.read(each))
        elif form == 'function': self.run(dict(zip(a[2], self.lent(names, a[0]))), a[1])
        elif form in {'move in', 'renew'}:  # a field, or in renew also a variable, gets a named or a new value
            new = self.moved(names, a[1]) if form == 'move in' else self.made(names, a[1])
            around, through = self.place(names, a[0][:-1]) if len(a[0]) > 1 else (None, ())
            self.touch(self.place(names, a[0])[0], through)
            if around: around.fields[a[0][-1]] = new
            else: names[a[0][0]] = new
        elif form == 'clear':  # of an enum
            storage, through = self.place(names, a[0])
            self.touch(storage, through)
            storage.fields['p'] = number(4)
        elif form == 'loop':
            for _ in range(2): self.inner(names, a[0])
        elif form == 'if': self.inner(names, a[0])
        elif form == 'each':
            buffer = self.place(names, a[0])[0]
            walked = self.reference(buffer)
            for at in list(buffer.fields):
                walked.use()
                self.inner(names, a[1], **{a[2]: self.reference(buffer.fields[at])})
                walked.use()
        elif form == 'arm':
            payload = self.place(names, a[0])[0].fields['p']
            if payload.ty == 'O': self.inner(names, a[1], **{a[2]: self.reference(payload)})
        elif form == 'defer': late.append(a[0])
        elif form in CLOSURES: self.closure(names, form, *a)
        else: self.task(names, *a)

    def read(self, lent): return total(lent) if isinstance(lent, Reference) else lent

    def closure(self, names, form, argument, captured):
        """The closure reads the place `captured`, or writes it in rcl."""
        def capture():
            closure = {}
            for name, mode in captures(form, captured).items():
                held = names.get(name)
                if held is None: raise Skip
                if not isinstance(held, Reference) and held.moved: raise Skip
                reference = self.reference(held.use(), (held, *held.through)) if isinstance(held, Reference) else self.reference(held)
                if mode == 'mut': self.touch(reference.to, (reference, *reference.through))
                closure[name] = reference
            return closure
        def body(): return total(self.place(closure, captured)[0])
        if form == 'fcl': closure = capture()
        if form == 'rcl': lent = self.shown(names, argument)
        else:
            storage, through = self.place(names, argument)
            self.touch(storage, through)
            lent = self.reference(storage, through)
        if form != 'fcl': closure = capture()
        closure[captured[0]].use()
        if form == 'rcl':
            written = self.write(*self.place(closure, captured))
            return self.say(total(lent), written)
        if form == 'fcl': self.say(body())
        self.write_through(lent)
        self.say(body(), total(lent))

    def task(self, names, arguments, beside):
        """A task that writes its `mut` arguments and reads all, beside a second one or a statement."""
        def result(lent):
            for (kind, *_), reference in zip(arguments, lent):
                if kind == 'mut': self.write_through(reference)
            return sum(map(total, lent))
        first = self.lent(names, arguments)
        if beside and beside[0] == 'task':
            second, others = self.lent(names, beside[1]), beside[1]
            printed = result(first)
            for (kind, *_), reference in zip(others, second):
                if kind == 'mut': self.write_through(reference)
            printed += sum(map(total, second))
        else:
            if beside: self.step(names, beside, [])
            for reference in first: reference.use()
            printed = result(first)
        for reference in first: reference.use()
        self.say(printed)


CLOSURES = {'wcl': 'wcl(mut {0}, fn [{1}]() -> u64 {{ return r_O({2}) }})', 'fcl': 'fcl(fn [{1}]() -> u64 {{ return r_O({2}) }}, mut {0})',
            'rcl': 'rcl({0}, fn [{1}]() -> u64 {{ return w_O(mut {2}) }})'}


def captures(form, place):
    """Only the written base needs mut, even if it also supplies an index."""
    def roots(path):
        yield path[0]
        for step in path[1:]:
            if isinstance(step, tuple): yield from roots(step[1])
    names = dict.fromkeys(roots(place), 'ref')
    if form == 'rcl': names[place[0]] = 'mut'
    return names


def indexed(place): return any(isinstance(step, tuple) or step.isdigit() for step in place[1:])


def judge(program):
    """('safe', output), ('unsafe', None) or ('skip', None)."""
    try: return 'safe', ''.join(line + '\n' for line in Model(program).output)
    except Stale: return 'unsafe', None
    except (Skip, KeyError): return 'skip', None


def placed(place):
    return place[0] + ''.join(f'[{placed(step[1])} % 2]' if isinstance(step, tuple) else f'[{step}]' if step.isdigit() else f'.{step}' for step in place[1:])


def text(expression):
    form, first, *more = expression
    if form == 'place': return placed(first)
    if form == 'pick': return f'pk({text(first)}, {text(more[0])}, {str(more[1]).lower()})'
    if form == 'mi': return f'mi({text(first)}).r'
    if form == 'view': return f'view({text(first)}.b)' if first[0] == 'place' and more[0] else f'bof({text(first)})'
    return f'{form}({text(first)})'


def record_text(record):
    form, *a = record
    if form == 'O': return f'try mo({a[0]})'
    if form == 'I': return f'I {{ r: ref {text(a[0])}, k: 5 }}' if a[0][0] == 'place' else f'mi({text(a[0])})'
    if form == 'S': return f'try ms({a[0]}, {", ".join(map(text, a[1:]))})'
    s, own, er, r = a
    return f'N {{ er: ref {text(er)}, i: {record_text(("I", r))}, s: move {s}, own: {f"move {own}" if isinstance(own, str) else f"try mo({own})"} }}'


class Writer:
    """The text of a program; the functions that it calls have names that start with NAME_."""

    def __init__(self, program):
        self.count, self.functions = 0, []
        body = self.body(program)
        self.text = ''.join(self.functions) + f'fn NAME() -> Error!void {{\n{body}}}\n'

    def new(self, start):
        self.count += 1
        return f'{start}{self.count}'

    def body(self, body, indent=1): return ''.join('    ' * indent + self.line(statement, indent) + '\n' for statement in body)

    def parameters(self, arguments, names):
        types = {'mut': 'mut {}', 'written': 'u64', 'ref': 'ref {}'}
        return ', '.join(f'{name}: {"[]u8" if kind == "ref" and ty == "V" else types[kind].format(TEXT[ty])}' for name, (kind, _, ty) in zip(names, arguments))

    def lent(self, arguments):
        return ', '.join(text(shown) if kind == 'ref' else f'mut {placed(shown)}' if kind == 'mut' else f'w_{ty}(mut {placed(shown)})' for kind, shown, ty in arguments)

    def call(self, start, arguments, body, names=None, result=''):
        name = f'NAME_{self.new(start)}'
        self.functions.append(f'fn {name}({self.parameters(arguments, names or [f"p{i}" for i in range(len(arguments))])}){result} {{ {body} }}\n')
        return f'{name}({self.lent(arguments)})'

    def spawned(self, arguments):
        writes = ''.join(f'let z{i} = w_{ty}(mut p{i}) ' for i, (kind, _, ty) in enumerate(arguments) if kind == 'mut')
        return self.call('task', arguments, f'{writes}return {" + ".join(f"r_{ty}(p{i})" for i, (_, _, ty) in enumerate(arguments))}', result=' -> u64')

    def line(self, statement, indent):
        form, *a = statement
        def block(body): return f'{{\n{self.body(body, indent + 1)}{"    " * indent}}}'
        if form == 'let': return f'mut {a[0]} = {record_text(a[1])}'
        if form == 'ref': return f'let {a[0]} = {"ref " if a[1][0] == "place" and a[2] != "V" else ""}{text(a[1])}'
        if form == 'write': return f'let {self.new("z")} = w_{a[1]}(mut {placed(a[0])})'
        if form == 'show': return f'print(r_{a[1]}({text(a[0])}))'
        if form == 'call':
            def read(at): return f'print(p{at})' if a[0][at][0] == 'written' else f'print(r_{a[0][at][2]}(p{at}))'
            steps = [f'let z{i} = w_{a[0][at][2]}(mut p{at})' if a[0][at][0] == 'mut' else read(at) for i, at in enumerate(a[1])]
            return self.call('call', a[0], ' '.join([*steps, *map(read, range(len(a[0])))]))
        if form == 'function': return 'try ' + self.call('part', a[0], f'\n{self.body(a[1])}', a[2], ' -> Error!void')
        if form == 'move in': return f'{placed(a[0])} = move {a[1]}'
        if form == 'renew': return f'{placed(a[0])} = {record_text(a[1])}'
        if form == 'clear': return f'{placed(a[0])} = En.A(4)'
        if form == 'loop': return f'for _ in 0..2 {block(a[0])}'
        if form == 'if': return f'if true {block(a[0])}'
        if form == 'each': return f'for {a[2]} in {placed(a[0])} {block(a[1])}'
        if form == 'arm': return f'match borrow {placed(a[0])} {{ En.A(_) {{ }} En.B({a[2]}) {block(a[1])} }}'
        if form == 'defer': return f'defer {self.line(a[0], indent)}'
        if form in CLOSURES:
            names = ', '.join(f'{mode} {name}' for name, mode in captures(form, a[1]).items())
            return CLOSURES[form].format(text(a[0]) if form == 'rcl' else placed(a[0]), names, placed(a[1]))
        scope, first, beside = self.new('w'), self.new('j'), a[1]
        lines = f'try task_scope {scope} = task.scope(task.sequential(), task.Policy.join_all) {{ let {first} = try spawn {scope}, {self.spawned(a[0])}'
        if beside and beside[0] == 'task':
            second = self.new('j')
            return (f'{lines} let {second} = try spawn {scope}, {self.spawned(beside[1])} let {first}r = try task.join(move {first}) '
                    f'let {second}r = try task.join(move {second}) print({first}r + {second}r) }}')
        return f'{lines} {self.line(beside, indent) if beside else ""} let {first}r = try task.join(move {first}) print({first}r) }}'


def paths(ty, place, wanted, writable, depth=0):
    """All places of a type in a place of type ty; writable: not through a reference."""
    if ty == wanted: yield place
    if depth > 5: return
    fields = {'0': 'O', '1': 'O'} if ty == 'BO' else {'1': '8'} if ty == 'Bu' and wanted == '8' and not writable else FIELDS.get(ty, {})
    for field, of in fields.items():
        if of[0] != '&' and (of != 'V' or not writable): yield from paths(of, (*place, field), wanted, writable, depth + 1)
        elif of[0] == '&' and not writable: yield from paths(of[1:], (*place, field), wanted, writable, depth + 1)


class Random:
    """Writes a program. Some start with a call that lends a place beside a part of it, some renew a record of references first."""

    def __init__(self, seed):
        self.rng, self.count, self.names = random.Random(seed), 0, []  # (name, type, whether it can be written)
        what = self.rng.random()
        self.renews, self.nests = what < 0.2, 0.2 <= what < 0.6
        self.near = self.hot = None  # a place that the next ones share a start with; the name that a statement just gave new references

    def new(self, start):
        self.count += 1
        return f'{start}{self.count}'

    def declare(self, start, ty, writable):
        self.names.append((self.new(start), ty, writable))
        return self.names[-1][0]

    def place(self, wanted, writable=False, of=None):
        rng = self.rng
        found = [place for name, ty, can in self.names if (can or not writable) and of in {None, name} for place in paths(ty, (name,), wanted, writable)]
        if not found: raise Skip
        if self.near and rng.random() < 0.6:
            for length in range(len(self.near) - 1, 0, -1):
                if alike := [place for place in found if place[:length] == self.near[:length]]: return rng.choice(alike)
        records = [place for place in found if any(place[0] == name and ty in {'S', 'N'} for name, ty, _ in self.names)]
        if records and rng.random() < 0.7: found = records
        for length in (1, 2):  # a name, then a field, then the rest: a record in another has the most places
            start = rng.choice(sorted({place[:length] for place in found}, key=repr))
            found = [place for place in found if place[:length] == start]
        chosen = rng.choice(found)
        if rng.random() < 0.25:
            for at in range(1, len(chosen)):
                if chosen[at - 1] == 'it' and chosen[at].isdigit():
                    index = self.place('u')
                    if not any(isinstance(step, tuple) for step in index): return (*chosen[:at], ('index', index), *chosen[at + 1:])
        return chosen

    def shown(self, wanted, of=None, depth=0):
        rng, what = self.rng, self.rng.random()
        if wanted == 'V':
            if what < 0.3: return 'place', self.place('V', of=of)
            if what < 0.4: return 'sv', ('place', self.place('S', of=of))
            return 'view', self.shown('O', of, 1), rng.random() < 0.7
        if wanted == 'O' and depth < 2:
            if what < 0.12: return 'pick', self.shown('O', of, depth + 1), self.shown('O', None, depth + 1), rng.random() < 0.5
            if what < 0.20: return rng.choice(['env', 'xof']), ('place', self.place('S', of=of))
            if what < 0.24: return 'mi', self.shown('O', of, 2)
        if wanted == 'u' and what < 0.2: return 'nof', self.shown('O', of, 1)
        return 'place', self.place(wanted, of=of)

    def written(self): return self.rng.choice(['O', 'O', 'O', 'u', 'Bu', 'BO', 'W', 'S', 'I'])

    def read(self): return self.rng.choice(['O', 'O', 'O', 'O', 'u', 'V', 'V', '8', 'Bu', 'BO', 'W', 'S', 'I', 'N'])

    def arguments(self, inner_calls=True):
        rng, ty = self.rng, self.written()
        known = any(name == self.hot for name, _, _ in self.names)
        first = self.place(ty, True, self.hot if known and rng.random() < 0.7 else None)
        self.near, arguments = first, [('mut', first, ty)]
        for _ in range(rng.randint(1, 3)):
            what, of, ty = rng.random(), first[0] if rng.random() < 0.7 else None, self.written()
            try:
                if what < 0.25: arguments.append(('mut', self.place(ty, True, of), ty))
                elif what < 0.33 and inner_calls: arguments.append(('written', self.place(ty, True, of), ty))
                else:
                    ty = self.read()
                    arguments.append(('ref', self.shown(ty, of), ty))
            except Skip: pass
        self.near = None
        rng.shuffle(arguments)
        return arguments

    def call(self):
        arguments = self.arguments()
        return 'call', arguments, [self.rng.randrange(len(arguments)) for _ in range(self.rng.randint(1, 4))]

    def nested_call(self):
        """A call that lends a place beside a part of it."""
        rng = self.rng
        name, ty = rng.choice([(name, ty) for name, ty, can in self.names if can and ty in {'S', 'N'}])
        owned = [(place, of) for of in ('O', 'W', 'S', 'N', 'I', 'BO', 'Bu', 'u') for place in paths(ty, (name,), of, True) if len(place) > 1]
        around, part = rng.choice([(a, b) for a in owned for b in owned if len(a[0]) < len(b[0]) and b[0][:len(a[0])] == a[0]])
        kinds = [('mut', 'mut'), ('mut', 'ref'), ('ref', 'mut')]
        arguments = [(kind, place if kind == 'mut' else ('place', place), of) for kind, (place, of) in zip(rng.choice(kinds), (around, part))]
        rng.shuffle(arguments)
        return 'call', arguments, rng.choice([[0, 1], [1, 0]])

    def references(self, ty, of=None):
        """A new S or I; its references are of the name `of` where that has some."""
        def shown(wanted): return self.shown(wanted, of if self.rng.random() < 0.7 else None)
        return ('I', shown('O')) if ty == 'I' else ('S', self.rng.randint(10, 90), shown('O'), shown('u'), shown('8'), shown('V'))

    def named(self, start, ty): return [name for name, of, _ in self.names if of == ty and name[0] == start]

    def record(self):
        rng, what = self.rng, self.rng.random()
        if what < 0.5:
            made = self.references('S')
            return 'let', self.declare('s', 'S', True), made
        if what < 0.8 and self.named('s', 'S'):
            owners = self.named('o', 'O')
            s, own = rng.choice(self.named('s', 'S')), rng.choice(owners) if owners and rng.random() < 0.35 else rng.randint(10, 90)
            made = 'N', s, own, self.shown('O'), self.shown('O')
            self.names = [each for each in self.names if each[0] not in {s, own}]
            return 'let', self.declare('n', 'N', True), made
        made = self.references('I')
        return 'let', self.declare('k', 'I', True), made

    def small(self):
        rng, what = self.rng, self.rng.random()
        records = [(name, ty) for name, ty, can in self.names if can and ty in {'S', 'N'}]
        if self.nests and records:
            self.nests = False
            return self.nested_call()
        if self.renews and records:
            self.renews = False
            name, ty = rng.choice(records)
            field = rng.choice([(name, 'i'), (name, 's')]) if ty == 'N' else (name,)
            made = self.references('I' if field[-1] == 'i' else 'S', name)
            self.hot = name
            return 'renew', field, made
        if what < 0.55: return self.call()
        if what < 0.65:
            ty = self.written()
            return 'write', self.place(ty, True), ty
        if what < 0.72:
            ty = self.read()
            return 'show', self.shown(ty), ty
        if what < 0.78: return 'clear', self.place('E', True)
        if what < 0.85:
            place = self.place('O', True)
            if len(place) < 2 or indexed(place) or not self.named('o', 'O'): raise Skip
            self.hot = place[0]
            return 'move in', place, rng.choice(self.named('o', 'O'))
        if what < 0.89:
            ty = rng.choice(['S', 'I'])
            place = self.place(ty, True)
            self.hot = place[0]
            return 'renew', place, self.references(ty, place[0])
        form = rng.choice(list(CLOSURES))
        return form, self.shown('O') if form == 'rcl' else self.place('O', True), self.place('O', form == 'rcl')

    def statement(self, depth=0):
        rng, what = self.rng, self.rng.random()
        if what < 0.2: return self.record()
        if what < 0.3:
            ty = rng.choice(['O', 'O', 'u', 'V', '8', 'S'])
            shown = self.shown(ty)
            return 'ref', self.declare('r', ty, False), shown, ty
        if depth < 2 and what < 0.55:
            outside, form = list(self.names), rng.random()
            try:
                if form < 0.35:
                    arguments = self.arguments(inner_calls=False)
                    self.names = []
                    names = [self.declare('q', ty, kind == 'mut') for kind, _, ty in arguments]
                    return 'function', arguments, self.block(depth + 1), names
                if form < 0.6: return rng.choice(['loop', 'if']), self.block(depth + 1)
                if form < 0.85:
                    form, ty = rng.choice([('each', 'BO'), ('arm', 'E')])
                    place, name = self.place(ty), self.declare('e', 'O', False)
                    return form, place, self.block(depth + 1), name
                arguments, beside = self.arguments(inner_calls=False), rng.random()
                return 'task', arguments, ('task', self.arguments(inner_calls=False)) if beside < 0.4 else self.small() if beside < 0.8 else None
            finally: self.names = outside
        return ('defer', self.call()) if what < 0.6 else self.small()

    def attempt(self, make):
        while True:
            names, count = list(self.names), self.count
            try: return make()
            except Skip: self.names, self.count = names, count

    def block(self, depth): return [self.attempt(lambda: self.statement(depth)) for _ in range(self.rng.randint(1, 3))]

    def program(self):
        rng = self.rng
        program = [('let', self.declare('o', 'O', True), ('O', rng.randint(1, 9))) for _ in range(2)]
        program.append(self.attempt(self.record))
        for _ in range(rng.randint(2, 6)):
            for _ in range(12):  # mostly statements that stay safe, so that the later ones are reached
                names, count, aimed = list(self.names), self.count, self.nests or self.renews
                statement = self.attempt(self.statement)
                verdict = judge([*program, statement])[0]
                if verdict == 'safe' or verdict == 'unsafe' and (aimed or rng.random() < 0.3): break
                self.names, self.count = names, count
            else: continue
            program.append(statement)
            if verdict == 'unsafe': return program
        for name, ty, _ in self.names:  # what is still there is read at the end
            read = 'show', ('place', (name,)), ty
            verdict = judge([*program, read])[0]
            if verdict == 'safe' or verdict == 'unsafe' and rng.random() < 0.2: program.append(read)
            if verdict == 'unsafe' and program[-1] is read: break
        return program


BODY = {'function': 2, 'loop': 1, 'if': 1, 'each': 2, 'arm': 2}


def smaller(body):
    """The program without one statement, argument or other task, also inside blocks."""
    for i, statement in enumerate(body):
        yield body[:i] + body[i + 1:]
        form, *a = statement
        if at := BODY.get(form):
            for inner in smaller(statement[at]): yield [*body[:i], (*statement[:at], inner, *statement[at + 1:]), *body[i + 1:]]
        if form == 'task' and a[1]: yield [*body[:i], (form, a[0], None), *body[i + 1:]]
        if form == 'call':
            for j in range(len(a[0]) * (len(a[0]) > 2)):
                yield [*body[:i], (form, a[0][:j] + a[0][j + 1:], [at - (at > j) for at in a[1] if at != j]), *body[i + 1:]]


def case(program):
    verdict, output = judge(program)
    return batches.Case(Writer(program).text, output if verdict == 'safe' else None, program)


def shrink(found, keep): return batches.reduced(found, smaller, judge, case, keep)


def cases_of(seed):
    programs = [Random(f'{seed}/{i}').program() for i in range(CASES)]
    return [case(program) for program in programs if judge(program)[0] != 'skip']


if __name__ == '__main__':
    raise SystemExit(batches.main(cases_of, PRELUDE, __doc__, shrink, ALLOWED))
