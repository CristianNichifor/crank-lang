#!/usr/bin/env python3
"""Random programs about errors with data, `try`, `catch`, `defer` and Cleanup, compared with a Python model.

    python3 tools/checks/error_programs.py --seeds 0:60
    python3 tools/checks/error_programs.py --seed 7 --show

The functions of a program return several types of result or an error whose data has fields of
every size; one error enum includes the other. They call the functions before them, pass a
failure on, handle it with a value or a block that leaves by `return`, `fail`, `break` or
`continue`, or keep the result. On every way out deferred calls print and change what they
name, and owners with a Cleanup print their end. Errors and enums with owners are taken apart
by arms that several variants share. The model follows "Destruction order" of SPEC.md.
"""
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import number_programs  # noqa: E402

FUNCTIONS, CALLS, STEPS = 9, 5, 3000
PRELUDE = '''import "base:cleanup"
enum Word { One, Two, Three }
error Low {
    A { at: i64 } = "a",
    B { x: i32, on: bool },
    C { k: u8, w: Word, z: i16 } = "c",
    D = "d",
    F { v: f32, x: i32 },
    U { big: u64 },
}
error High { H { at: i64 } = "h", include Low, G, K { on: bool, x: i32 } }
type Big { a: i64, b: u8, c: i32 }
type Loud { id: i32 }
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Self) { print("drop", self.id) } }
enum Job { Read { a: Loud, n: i32, b: Loud }, Write { b: Loud, extra: Loud, n: i32, a: Loud }, Other { n: i32, a: Loud, b: Loud, last: Loud }, Idle, Rest }
fn note(n: i32) { print("note", n) }
fn peek(v: ref Loud) { print("peek", v.id) }
fn end(v: Loud) { print("end", v.id) }
fn bump(n: mut i32) {
    n = (n * 2 + 1) % 1000
    print("bump", n)
}
fn both(v: Loud, n: i32) -> i32 {
    print("both", v.id, n)
    return (v.id + n) % 1000
}
fn take(v: Loud, n: i32) -> Low!i32 {
    defer peek(v)
    if n % 3 == 0 { fail Low.B { x: v.id, on: n % 2 == 0 } }
    return (v.id + n) % 1000
}
fn job(kind: i32, id: i32) -> Job {
    if kind == 0 { return Job.Read { a: Loud { id }, n: id + 1, b: Loud { id: id + 2 } } }
    if kind == 1 { return Job.Write { b: Loud { id }, extra: Loud { id: id + 1 }, n: id + 2, a: Loud { id: id + 3 } } }
    if kind == 2 { return Job.Other { n: id, a: Loud { id: id + 1 }, b: Loud { id: id + 2 }, last: Loud { id: id + 3 } } }
    if kind == 3 { return Job.Idle }
    return Job.Rest
}
fn show_low(e: Low) {
    match e {
        Low.B { x, on: _ }, Low.F { v: _, x } { print("x", x) }
        Low.A { at } { print("at", at) }
        Low.C { k, w, z } { print("c", k, w, z) }
        Low.U { big } { print("u", big) }
        Low.D { print("d") }
    }
    print(error_name(e))
}
fn show_high(e: High) {
    match e {
        High.F { v, x } { print("f", (v * 2.0) as i32, x) }
        High.A { at }, High.H { at } { print("at", at) }
        High.K { on, x }, High.B { x, on } { print("x", x, on) }
        High.C { k, w: _, z } { print("c", k, z) }
        High.D, High.G { print("plain") }
        High.U { big } { print("u", big) }
    }
    print(error_name(e))
}
'''
WORDS = ('One', 'Two', 'Three')


def low_byte(text): return str(int(text) & 255) if text.isdigit() else f'({text} & 255)'


# (type, how it is written, what the model has, how it is printed, what is printed): all of a number k from 0 to 999.
RESULTS = {
    **{ty: (lambda k, spread=spread: spread.write(int(k) if k.isdigit() else k), spread.held, lambda x: x, str) for ty, spread in number_programs.SPREAD.items()},
    'i32': (lambda k: k, lambda k: k, lambda x: x, str),  # a call takes this result as a number
    'bool': (lambda k: f'{k} % 2 == 0', lambda k: k % 2 == 0, lambda x: x, lambda v: str(v).lower()),
    'f64': (lambda k: f'{k} as f64 * 0.5', lambda k: k, lambda x: f'({x} * 2.0) as i32', str),
    'Big': (lambda k: f'Big {{ a: {k} as i64 * -5000000000, b: {low_byte(k)} as u8, c: {k} }}', lambda k: (k * -5000000000, k & 255, k),
            lambda x: f'{x}.a, {x}.b, {x}.c', lambda v: ' '.join(map(str, v))),
    'Loud': (lambda k: f'Loud {{ id: {k} }}', lambda k: Owner(k), lambda x: f'{x}.id', lambda v: str(v.id)),
    'void': (None, lambda k: None, None, None)}


OFTEN = [ty for ty in RESULTS if ty not in number_programs.SPREAD or ty == 'i32']


class Owner:
    def __init__(self, ident): self.id, self.live = ident, True


class Leave(Exception):
    """`return`, `fail`, `break` and `continue`."""
    def __init__(self, how, value=None): self.how, self.value = how, value


class Long(Exception): pass


class Frame:
    def __init__(self, n, log, out): self.vars, self.log, self.out, self.scopes = {'n': n}, log, out, []

    def __getitem__(self, name): return self.log[0] if name == 'log' else self.vars[name]

    def __setitem__(self, name, value):
        if name == 'log': self.log[0] = value
        else: self.vars[name] = value

    def say(self, *values):
        self.out.append(' '.join(map(str, values)))
        if len(self.out) > STEPS: raise Long

    def own(self, owner):
        self.scopes[-1][1].append(owner)
        return owner

    def drop(self, owner):
        if owner.live:
            owner.live = False
            self.say('drop', owner.id)


def shown(error, high):
    """What show_low and show_high print."""
    name, f = error
    enum = 'High' if high else 'Low'
    if name in 'AH': line = f'at {f[0]}'
    elif name == 'K': line = f'x {f[1]} {str(f[0]).lower()}'
    elif name == 'B': line = f'x {f[0]}' + (f' {str(f[1]).lower()}' if high else '')
    elif name == 'C': line = f'c {f[0]} {f[2]}' if high else f'c {f[0]} Word.{WORDS[f[1]]} {f[2]}'
    elif name == 'F': line = f'f {f[0]} {f[1]}' if high else f'x {f[1]}'
    elif name == 'U': line = f'u {f[0]}'
    else: line = 'plain' if high else 'd'
    return [line, f'{enum}.{name}']


# The fields of each variant, written with and computed from two numbers.
FAILURES = {
    'A': (lambda k, m: f'{{ at: {k} as i64 * -7000000000 }}', lambda k, m: (k * -7000000000,)),
    'B': (lambda k, m: f'{{ on: {m} % 2 == 1, x: -{k} }}', lambda k, m: (-k, m % 2 == 1)),
    'D': (lambda k, m: '', lambda k, m: ()),
    'F': (lambda k, m: f'{{ v: {k} as f32 * 0.5, x: {m} }}', lambda k, m: (k, m)),
    'U': (lambda k, m: f'{{ big: 18446744073709551615 - {k} as u64 }}', lambda k, m: (2 ** 64 - 1 - k,)),
    'H': (lambda k, m: f'{{ at: {k} as i64 * 9000000000 }}', lambda k, m: (k * 9000000000,)),
    'G': (lambda k, m: '', lambda k, m: ()),
    'K': (lambda k, m: f'{{ x: {k}, on: {m} % 2 == 0 }}', lambda k, m: (m % 2 == 0, k))}


class Function:
    def __init__(self, rng, index, before):
        self.rng, self.index, self.before, self.names = rng, index, before, 0
        self.high, self.result = rng.random() < .5, rng.choice(list(RESULTS) if rng.random() < .3 else OFTEN)
        self.error = 'High' if self.high else 'Low'
        self.visible, self.loops = ['n', 'log'], 0
        lines, self.body = self.block(3, rng.randint(3, 6), self.leave_with_result)
        self.name = f'f{index}'
        self.text = '\n'.join([f'fn {self.name}(n: i32, log: mut i32) -> {self.error}!{self.result} {{', *indented(lines), '}', ''])

    def call(self, n, log, out):
        """The value, or Leave('fail', (variant, fields))."""
        frame = Frame(n, log, out)
        try: self.body(frame)
        except Leave as leave:
            if leave.how == 'return': return leave.value
            raise
        return None

    def fresh(self, prefix):
        self.names += 1
        return f'{prefix}{self.names}'

    # Numbers from 0 to 999.
    def number(self, log=True):
        r, n = self.rng, self.rng.randrange(1000)
        names = [v for v in self.visible if log or v != 'log']
        roll, name = r.random(), r.choice(names)
        if roll < .2: return str(n), lambda e: n
        if roll < .6: return name, lambda e: e[name]
        other = r.choice(names)
        return f'(({name} * 3 + {other} + {n}) % 1000)', lambda e: (e[name] * 3 + e[other] + n) % 1000

    def condition(self):
        (text, value), k = self.number(), self.rng.randint(2, 3)
        return f'{text} % {k} == 0', lambda e: value(e) % k == 0

    def made(self, kind):
        """A result of the type from a number."""
        text, value = self.number()
        if kind == 'void': return '', lambda e: None
        write, make, _, _ = RESULTS[kind]
        return write(text), lambda e: make(value(e))

    def failure(self):
        r = self.rng
        name = r.choice('ABCDFU' + ('HGK' if self.high else ''))
        (k, first), (m, second) = self.number(), self.number()
        if name == 'C':
            w = r.randrange(3)
            return (f'fail {self.error}.C {{ z: -({m} as i16), k: {low_byte(k)} as u8, w: Word.{WORDS[w]} }}',
                    lambda e: ('C', (first(e) & 255, w, -second(e))))
        write, make = FAILURES[name]
        return f'fail {self.error}.{name} {write(k, m)}'.rstrip(), lambda e: (name, make(first(e), second(e)))

    # Blocks.
    def block(self, depth, count, last=None):
        """(lines, function)."""
        lines, steps, seen = [], [], len(self.visible)
        moves = []
        for _ in range(count):
            text, step = self.statement(depth, moves)
            lines += text
            steps.append(step)
        for text, step in moves:
            lines += text
            steps.append(step)
        if last is not None:
            text, step = last()
            lines += text
            steps.append(step)
        del self.visible[seen:]

        def run(e, calls=(), names=()):
            """An arm starts with the calls it defers and the owners it binds."""
            e.scopes.append(([*calls], [*names]))
            try:
                for step in steps: step(e)
            finally:
                if sys.exc_info()[0] is not Long:
                    defers, owners = e.scopes[-1]
                    for call in reversed(defers): call(e)
                    for owner in reversed(owners): e.drop(owner)
                    e.scopes.pop()
        return lines, run

    def leave_with_result(self):
        text, value = self.made(self.result)

        def run(e): raise Leave('return', value(e))
        return [f'return {text}'.rstrip()], run

    def leave(self):
        """A statement that leaves a branch."""
        roll = self.rng.random()
        if self.loops and roll < .4:
            how = self.rng.choice(('break', 'continue'))

            def jump(e): raise Leave(how)
            return [how], jump
        if roll < .7:
            text, value = self.failure()

            def fail(e): raise Leave('fail', value(e))
            return [text], fail
        return self.leave_with_result()

    def statement(self, depth, moves):
        r = self.rng
        kinds = ['defer'] * 4 + ['owner'] * 2 + ['moved', 'ended', 'change', 'change', 'say']
        if self.before: kinds += ['try'] * 4 + ['value'] * 2 + ['handled'] * 4 + ['kept', 'pending'] + ['void'] * 2
        kinds += ['take']
        if depth: kinds += ['if'] * 4 + ['leave'] * 3 + ['loop'] * 2 + ['match'] * 2
        kind = r.choice(kinds)
        if kind in {'moved'}: return self.do_moved(moves)
        return getattr(self, f'do_{kind}')(depth)

    def do_say(self, depth):
        text, value = self.number()
        return [f'print("say", {text})'], lambda e: e.say('say', value(e))

    def do_change(self, depth):
        name, (text, value) = self.rng.choice([v for v in self.visible if v[0] in 'lx']), self.number()
        return [f'{name} = {text}'], lambda e: e.__setitem__(name, value(e))

    def do_defer(self, depth):
        if self.rng.random() < .4:
            name = self.rng.choice([v for v in self.visible if v[0] in 'lx'])

            def bump(e):
                e[name] = (e[name] * 2 + 1) % 1000
                e.say('bump', e[name])
            return [f'defer bump(mut {name})'], lambda e: e.scopes[-1][0].append(bump)
        text, value = self.number()
        return [f'defer note({text})'], lambda e: e.scopes[-1][0].append(lambda e: e.say('note', value(e)))

    def owner(self):
        text, value = self.number()
        name = self.fresh('v')

        def run(e): e[name] = e.own(Owner(value(e)))
        return name, [f'let {name} = Loud {{ id: {text} }}'], run

    def do_owner(self, depth):
        """It is read by a deferred call, so it lives to the end of the block."""
        name, lines, make = self.owner()

        def run(e):
            make(e)
            e.scopes[-1][0].append(lambda e, owner=e[name]: e.say('peek', owner.id))
        return [*lines, f'defer peek({name})'], run

    def do_ended(self, depth):
        name, lines, make = self.owner()

        def run(e):
            make(e)
            owner = e[name]
            owner.live = False

            def end(e):
                e.say('end', owner.id)
                e.say('drop', owner.id)
            e.scopes[-1][0].append(end)
        return [*lines, f'defer end(move {name})'], run

    def do_moved(self, moves):
        """It waits for the end of the block, where a call takes it; a way out before that ends it."""
        name, lines, make = self.owner()

        def move(e):
            e[name].live = False
            e.say('end', e[name].id)
            e.say('drop', e[name].id)
        moves.append(([f'end(move {name})'], move))
        return lines, make

    def do_take(self, depth):
        name, lines, make = self.owner()
        (text, value), got = self.number(), self.fresh('x')

        def run(e):
            make(e)
            n, owner = value(e), e[name]
            owner.live = False
            e.say('peek', owner.id)
            e.say('drop', owner.id)
            if n % 3 == 0: raise Leave('fail', ('B', (owner.id, n % 2 == 0)))
            e[got] = (owner.id + n) % 1000
        self.visible.append(got)
        return [*lines, f'mut {got} = try take(move {name}, {text})'], run

    # Calls.
    def callee(self, passed=False, kinds=None):
        found = [f for f in self.before if (self.high or not f.high or not passed) and (kinds is None or f.result in kinds)]
        return self.rng.choice(found) if found else None

    def called(self, f):
        text, value = self.number(log=False)  # the call lends `log` itself
        return f'{f.name}({text}, mut log)', lambda e: f.call(value(e), e.log, e.out)

    def bound(self, f, name):
        """What follows a `let` of the result: it is printed, and an owner is read by a deferred call."""
        if f.result == 'void': return [], lambda e, v: None
        _, _, read, say = RESULTS[f.result]

        def run(e, v):
            e[name] = v
            if f.result == 'Loud':
                e.own(v)
                e.scopes[-1][0].append(lambda e: e.say('peek', v.id))
            e.say('got', say(v))
        return [*([f'defer peek({name})'] if f.result == 'Loud' else []), f'print("got", {read(name)})'], run

    def do_try(self, depth):
        f = self.callee(passed=True)
        if f is None: return self.do_say(depth)
        (text, call), name = self.called(f), self.fresh('g')
        lines, keep = self.bound(f, name)
        return [f'let {name} = try {text}' if f.result != 'void' else f'try {text}', *lines], lambda e: keep(e, call(e))

    def do_value(self, depth):
        f = self.callee(kinds=set(RESULTS) - {'void'})
        if f is None: return self.do_say(depth)
        (text, call), name, (other, value) = self.called(f), self.fresh('g'), self.made(f.result)
        lines, keep = self.bound(f, name)

        def run(e):
            try: v = call(e)
            except Leave: v = value(e)
            keep(e, v)
        return [f'let {name} = {text} catch {other}', *lines], run

    def handler(self, f, depth, last):
        """The block of a catch: it shows the error and leaves, or for a void call may reach its end."""
        lines, run = self.block(0, self.rng.randint(0, 2), last)
        error = self.fresh('e')

        def handle(e, failure):
            for line in shown(failure, f.high): e.say(line)
            run(e)
        return [f'catch |{error}| {{', f'    show_{"high" if f.high else "low"}({error})', *indented(lines), '}'], handle

    def do_handled(self, depth):
        f = self.callee(kinds=set(RESULTS) - {'void'})
        if f is None: return self.do_say(depth)
        (text, call), name = self.called(f), self.fresh('g')
        same = f.high == self.high and self.rng.random() < .3
        (head, *rest), handle = self.handler(f, depth, None if same else self.leave)
        if same:  # the caught error goes on
            error = head.split('|')[1]
            rest.insert(-1, f'    fail {error}')
        lines, keep = self.bound(f, name)

        def run(e):
            try: v = call(e)
            except Leave as leave:
                if leave.how != 'fail': raise
                handle(e, leave.value)
                raise leave
            keep(e, v)
        return [f'let {name} = {text} {head}', *rest, *lines], run

    def do_void(self, depth):
        f = self.callee(kinds={'void'})
        if f is None: return self.do_say(depth)
        text, call = self.called(f)
        (head, *rest), handle = self.handler(f, depth, None if self.rng.random() < .7 else self.leave)

        def run(e):
            try: call(e)
            except Leave as leave: failure = leave.value
            else: return
            handle(e, failure)
        return [f'{text} {head}', *rest], run

    def do_kept(self, depth):
        """The result itself is kept, compared and handled later, twice."""
        f = self.callee(passed=True, kinds={*number_programs.SPREAD, 'bool'})
        if f is None: return self.do_say(depth)
        (text, call), name, (other, value) = self.called(f), self.fresh('r'), self.made(f.result)
        say = RESULTS[f.result][3]

        def run(e):
            try: failure, v = None, call(e)
            except Leave as leave: failure, v = leave, None
            w = value(e) if failure else v
            e.say('kept', say(w), 'true')
            if failure: raise failure
            e.say('got', say(v))
        x, y = self.fresh('g'), self.fresh('g')
        return [f'let {name} = {text}', f'let {x} = {name} catch {other}', f'print("kept", {x}, {name} == {name})',
                f'let {y} = try {name}', f'print("got", {y})'], run

    def do_pending(self, depth):
        """An owner waits as an argument while a later argument fails."""
        f = self.callee(passed=True, kinds={'i32'})
        if f is None: return self.do_take(depth)
        (ident, value), (text, call), name = self.number(), self.called(f), self.fresh('x')

        def run(e):
            owner = Owner(value(e))
            try: n = call(e)
            except Leave:
                e.drop(owner)
                raise
            e.say('both', owner.id, n)
            e.drop(owner)
            e[name] = (owner.id + n) % 1000
        self.visible.append(name)
        return [f'mut {name} = both(Loud {{ id: {ident} }}, try {text})'], run

    # Branches.
    def do_if(self, depth):
        text, condition = self.condition()
        lines, run = self.block(depth - 1, self.rng.randint(1, 3))
        others, other = self.block(depth - 1, self.rng.randint(0, 2))
        return ([f'if {text} {{', *indented(lines), *(['} else {', *indented(others)] if others else []), '}'],
                lambda e: run(e) if condition(e) else other(e))

    def do_leave(self, depth):
        text, condition = self.condition()
        lines, run = self.block(0, self.rng.randint(0, 2), self.leave)
        return [f'if {text} {{', *indented(lines), '}'], lambda e: run(e) if condition(e) else None

    def do_loop(self, depth):
        rounds = self.rng.randint(1, 3)
        self.loops += 1
        lines, body = self.block(depth - 1, self.rng.randint(1, 3))
        self.loops -= 1

        def run(e):
            for _ in range(rounds):
                try: body(e)
                except Leave as leave:
                    if leave.how == 'break': break
                    if leave.how != 'continue': raise
        return [f'for _i in 0..{rounds} {{', *indented(lines), '}'], run

    def do_match(self, depth):
        """Owners in the fields of an enum, taken by an arm of three variants or by two arms."""
        (kind, which), (ident, value), a, b, n = self.number(), self.number(), self.fresh('v'), self.fresh('v'), self.fresh('m')
        shared = self.rng.random() < .7
        self.visible.append(n)
        lines, run = self.block(depth - 1, self.rng.randint(1, 3))
        others, other = self.block(depth - 1, self.rng.randint(0, 2))
        self.visible.remove(n)
        idle, rest = self.block(0, self.rng.randint(0, 1))
        peeks = [f'    defer peek({a})', f'    defer peek({b})']
        read, write, last = f'Job.Read {{ a: {a}, n: {n}, b: {b} }}', f'Job.Write {{ b: {b}, extra: _, n: {n}, a: {a} }}', f'Job.Other {{ n: {n}, a: {a}, b: {b}, last: _ }}'

        def go(e):
            k, i = which(e) % 5, value(e) % 990
            if k > 2: return rest(e)
            ids = ((i, i + 1, i + 2), (i + 3, i + 2, i), (i + 1, i, i + 2))[k]
            if k: e.say('drop', i + (1 if k == 1 else 3))
            one, two = Owner(ids[0]), Owner(ids[2])
            e[n] = ids[1] % 1000
            calls = [lambda e: e.say('peek', one.id), lambda e: e.say('peek', two.id)]
            # The names of an arm are declared in the field order of its first variant.
            if shared or k == 0: run(e, calls, (one, two))
            else: other(e, calls, (two, one))
        first = [f'{read}, {write}, {last} {{', *peeks, *indented(lines), '}'] if shared else [
            f'{read} {{', *peeks, *indented(lines), '}', f'{write}, {last} {{', *peeks, *indented(others), '}']
        return [f'match job({kind} % 5, {ident} % 990) {{', *indented([*first, 'Job.Idle, Job.Rest {', *indented(idle), '}']), '}'], go


def indented(lines): return ['    ' + line for line in lines]


def generate(seed):
    """(source, output)."""
    rng = random.Random(f'errors:{seed}')
    functions = []
    for i in range(FUNCTIONS): functions.append(Function(rng, i, functions[-4:]))
    lines, output = [], []
    for f in functions:
        for _ in range(CALLS):
            n, log, out = rng.randrange(1000), [rng.randrange(1000)], []
            lines_of = [f'    log = {log[0]}', f'    print("{f.name}", {n}, log)']
            head = f'{f.name} {n} {log[0]}'
            try:
                try: result = f.call(n, log, out)
                except Leave as leave: out += shown(leave.value, f.high)
                else: out += [*([f'drop {result.id}'] if f.result == 'Loud' else []), 'done']
            except Long: continue
            _, _, read, say = RESULTS[f.result]
            lines += [*lines_of, f'    go_{f.name}({n}, mut log)', '    print(log)']
            output += [head, *out, str(log[0])]
    goes = []
    for f in functions:
        name = 'show_high' if f.high else 'show_low'
        keep = f'let _g = f_({"n"}, mut log)'.replace('f_', f.name) if f.result != 'void' else f'{f.name}(n, mut log)'
        goes.append('\n'.join([f'fn go_{f.name}(n: i32, log: mut i32) {{', f'    {keep} catch |e| {{', f'        {name}(e)', '        return', '    }',
                               '    print("done")', '}', '']))
    source = '\n'.join([PRELUDE, *(part for f, go in zip(functions, goes) for part in (f.text, go)), 'fn main() {', '    mut log = 0', *lines, '}', ''])
    return source, ''.join(line + '\n' for line in output)


if __name__ == '__main__':
    raise SystemExit(number_programs.whole_programs(generate, __doc__))
