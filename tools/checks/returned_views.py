"""Random programs whose views and refs come out of random calls, against a model of pointers.

SPEC.md ("Mutable parameter exclusivity"): a slice or a ref that a call returns holds the arguments that it can
come from, and of a record only the fields that the call shows. A seed gives a few helpers with random bodies
(branches, loops, calls of each other, direct and mutual recursion, results in a record or an error result) and
a caller that keeps what they return, writes fields, arrays, buffers and whole records, and reads again.

The model runs the same statements on storages with a version and shares nothing with the compiler. A view
knows the version that its storage had when the view was made.

- a view read after its storage was written, moved or freed, in an accepted program: a finding (unsound).
- a refusal of a program whose views and writes never use the same field of a record: a finding.
- a crash of the compiler or of its replay of the IR, or a refusal that is not about borrowing: a finding.
  The replay may say that calls are nested too deep for its budget; such a program is only counted.
- an accepted program must print what the model prints: on the interpreter, native with
  AddressSanitizer and UBSan, a native release build, Clang Wasm and Direct Wasm.

    python3 tools/checks/returned_views.py --seeds 0:300 --jobs 2
    python3 tools/checks/returned_views.py --seed 17

With --moving the programs also have mut views that are set again, in branches, loops, a loop over the view itself,
defers and helpers, and arrays and buffers that end with an inner block (SPEC.md, "Read-only views and origins").
Such views also show what the ref fields of a record refer to, are set inside closures and in match arms that
several variants share, and come back through a record that holds a ref beside a view.
"""
import argparse
import collections
import functools
import random
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.checks.ownership_programs import BACKENDS, attempt, check  # noqa: E402

REFUSED = {'E112', 'E172', 'E715'}
# A view that would outlive its storage, or a local record that a call got by address: a call may return a view of
# the record itself. Only programs with storage or such records in a block have one, and it is not about fields.
SCOPED = {'E171', 'E245'}
HEAD = '''import "base:mem"
error Error { include mem.Error, No }
type Inner { a: Buffer(u8), b: [4]u8, n: u64 }
type Item { name: [4]u8, tag: [4]u8 }
type Rec { x: Buffer(u8), y: Buffer(u8), z: [4]u8, i: Inner, j: Inner, rows: Buffer(Item), pair: [2]Inner }
type Held { t: []u8, u: []u8, own: Buffer(u8), sub: Inner }
type Two { t: []u8, u: []u8 }
fn bytes(s: u8) -> Error!Buffer(u8) {
    mut h = system_allocator()
    mut b = try buffer.fill(mut h, 4, s)
    b[1] = s + 1
    b[2] = s + 2
    return move b
}
fn inner(s: u8) -> Error!Inner { return Inner { a: try bytes(s), b: [4]u8 { s + 3, s + 4, s + 5, s + 6 }, n: s as u64 } }
fn item(s: u8) -> Item { return Item { name: [4]u8 { s, s + 1, s + 2, s + 3 }, tag: [4]u8 { s + 4, s + 5, s + 6, s + 7 } } }
fn items(s: u8) -> Error!Buffer(Item) {
    mut h = system_allocator()
    mut b = try buffer.reserve(Item, mut h, 2)
    try buffer.push(mut b, item(s))
    try buffer.push(mut b, item(s + 8))
    return move b
}
fn rec(s: u8) -> Error!Rec {
    return Rec {
        x: try bytes(s), y: try bytes(s + 10), z: [4]u8 { s + 20, s + 21, s + 22, s + 23 }, i: try inner(s + 30),
        j: try inner(s + 40), rows: try items(s + 50), pair: [2]Inner { try inner(s + 70), try inner(s + 80) }
    }
}
fn grow(b: mut Buffer(u8)) -> usize {
    let n = b.len % 40 + 13
    buffer.truncate(mut b, 0)
    for _ in 0..n { buffer.push(mut b, 200) catch return 0 }
    return 1
}
fn grow_items(b: mut Buffer(Item)) -> usize {
    let n = b.len % 9 + 3
    buffer.truncate(mut b, 0)
    for _ in 0..n { buffer.push(mut b, item(210)) catch return 0 }
    return 1
}
fn poke(a: mut []u8) -> usize { a[0] = (a[0] + 1) % 250 a[1] = 201 return 1 }
fn wipe(i: mut Inner) -> usize { let _g = grow(mut i.a) let _h = poke(mut i.b) i.n += 1 return 1 }
fn wipe_all(r: mut Rec) -> usize {
    let _g = grow(mut r.x) let _h = grow(mut r.y) let _i = poke(mut r.z) let _j = wipe(mut r.i) let _k = wipe(mut r.j)
    let _l = grow_items(mut r.rows) let _m = wipe(mut r.pair[0])
    return wipe(mut r.pair[1])
}
fn show(v: []u8) { mut s: u64 = 0 for x in v { s = (s * 7 + x as u64) % 100003 } print(v.len, s) }
fn put(b: mut Buffer(u8), v: []u8) { let _n = grow(mut b) show(v) }
fn put_last(v: []u8, b: mut Buffer(u8)) { let _n = grow(mut b) show(v) }
fn put_array(b: mut []u8, v: []u8) { let _n = poke(mut b) show(v) }
fn put_inner(b: mut Inner, v: []u8) { let _n = wipe(mut b) show(v) }
fn put_count(b: mut Buffer(u8), v: []u8, n: usize) { let _n = grow(mut b) show(v) print(n) }
fn put_two(b: mut Buffer(u8), c: mut Buffer(u8), v: []u8, w: []u8) { let _n = grow(mut b) let _m = grow(mut c) show(v) show(w) }
fn read_count(v: []u8, w: []u8, n: usize) { show(v) show(w) print(n) }
fn read_put(v: []u8, w: []u8, b: mut Buffer(u8)) { let _n = grow(mut b) show(v) show(w) }
fn read_poke(v: []u8, w: []u8, b: mut []u8) { let _n = poke(mut b) show(v) show(w) }
fn show_inner(i: ref Inner) { show(view(i.a)) show(i.b[0..]) print(i.n) }
fn show_item(i: ref Item) { show(i.name[0..]) show(i.tag[0..]) }
fn cut(v: []u8, k: usize) -> []u8 { if k > v.len { return v } return v[k..] }
fn same(comptime T: Type, v: []T) -> []T { return v }
fn tried(v: []u8, k: usize) -> Error![]u8 { if k == 4 { fail Error.No } return v }
fn twice(f: ref fn()) { f() f() }
trait Shown { fn text(self: ref Self) -> []u8 }
impl Shown for Inner { fn text(self: ref Inner) -> []u8 { return view(self.a) } }
impl Shown for Item { fn text(self: ref Item) -> []u8 { return self.tag[0..] } }
impl Shown for Rec { fn text(self: ref Rec) -> []u8 { return Shown.text(self.j) } }
'''
# Only with --moving.
MORE = '''type Link { near: ref Inner, far: ref Inner }
type Seen { near: ref Inner, t: []u8 }
enum Piece { Word([]u8), Line { count: usize, text: []u8 }, Blank }
enum Own { One(Buffer(u8)), Two { count: usize, data: Buffer(u8) }, None }
fn link(a: ref Inner, b: ref Inner) -> Link { return Link { near: ref a, far: ref b } }
fn seen(a: ref Inner, v: []u8) -> Seen { return Seen { near: ref a, t: v } }
'''
# The kinds of places: bytes is Buffer(u8), array [4]u8, rows Buffer(Item), pair [2]Inner, view []u8.
FIELDS = {'Rec': {'x': 'bytes', 'y': 'bytes', 'z': 'array', 'i': 'Inner', 'j': 'Inner', 'rows': 'rows', 'pair': 'pair'},
          'Inner': {'a': 'bytes', 'b': 'array'}, 'Item': {'name': 'array', 'tag': 'array'},
          'Held': {'t': 'view', 'u': 'view', 'own': 'bytes', 'sub': 'Inner'},
          'Link': {'near': 'Inner', 'far': 'Inner'}, 'Seen': {'near': 'Inner', 't': 'view'}}
ELEMENT = {'rows': 'Item', 'pair': 'Inner'}
PARAMETER = {'view': '[]u8', 'Inner': 'ref Inner', 'Rec': 'ref Rec', 'bytes': 'ref Buffer(u8)', 'rows': 'ref Buffer(Item)',
             'Item': 'ref Item', 'n': 'usize', 'mut bytes': 'mut Buffer(u8)', 'Held': 'ref Held', 'Link': 'ref Link', 'Seen': 'ref Seen'}
RESULT = {'view': '[]u8', 'Inner': 'ref Inner', 'Item': 'ref Item', 'tried': 'Error![]u8', 'Two': 'Two'}


# The model --------------------------------------------------------------------------------------------------------

class Storage:
    """One piece of memory; its version changes with each write of it."""

    def __init__(self, data): self.data, self.version = data, 0

    def parts(self): return [x for x in self.data if isinstance(x, Record)]


class Record:
    def __init__(self, kind, **fields): self.kind, self.fields, self.version = kind, fields, 0

    def parts(self): return [x for x in self.fields.values() if isinstance(x, (Storage, Record))]

    def store(self, other):
        """Another value takes this place: the fields stay where they are and hold other data."""
        for name, old in self.fields.items():
            if isinstance(old, Record): old.store(other.fields[name])
            elif isinstance(old, Storage): old.version += 1; old.data = other.fields[name].data
            else: self.fields[name] = other.fields[name]; self.version += 1


def state(place): return place.version + sum(map(state, place.parts()))


def renew(place):
    place.version += 1
    for part in place.parts(): renew(part)


def reach(value):
    """Every storage and record that a view, a ref or a place gives access to."""
    if isinstance(value, View): return [value.storage]
    if isinstance(value, Ref): value = value.place
    if isinstance(value, Record) and value.kind in {'Link', 'Seen'}: return [x for part in value.fields.values() for x in reach(part)]
    return [value] + [x for part in value.parts() for x in reach(part)] if isinstance(value, (Storage, Record)) else []


class View:
    def __init__(self, storage, start=0, length=None, version=None):
        self.storage, self.start = storage, start
        self.length = len(storage.data) if length is None else length
        self.version = storage.version if version is None else version


class Ref:
    def __init__(self, place): self.place, self.state = place, state(place)


def new_bytes(s): return Storage([s, s + 1, s + 2, s])


def new_inner(s): return Record('Inner', a=new_bytes(s), b=Storage([s + 3, s + 4, s + 5, s + 6]), n=s)


def new_item(s): return Record('Item', name=Storage([s, s + 1, s + 2, s + 3]), tag=Storage([s + 4, s + 5, s + 6, s + 7]))


def new_rec(s):
    return Record('Rec', x=new_bytes(s), y=new_bytes(s + 10), z=Storage([s + 20, s + 21, s + 22, s + 23]), i=new_inner(s + 30),
                  j=new_inner(s + 40), rows=Storage([new_item(s + 50), new_item(s + 58)]), pair=Storage([new_inner(s + 70), new_inner(s + 80)]))


class Moving:
    """A mut view: what it shows now. Its blocks share it."""
    def __init__(self, value): self.value = value


class Failed(Exception): pass          # a call returned an error


class Leaves(Exception): pass          # try hands the error on


class TooLong(Exception): pass


class Returned(Exception):
    def __init__(self, value): self.value = value


class Model:
    def __init__(self, functions): self.functions, self.out, self.stale, self.steps = functions, [], False, 0

    def step(self):
        self.steps += 1
        if self.steps > 6000: raise TooLong

    def followed(self, value):
        if not isinstance(value, Ref): return value
        self.stale |= state(value.place) != value.state
        return value.place

    def read(self, view):
        self.stale |= view.storage.version != view.version
        return view.storage.data[view.start:view.start + view.length]

    def show(self, view):
        found = 0
        for x in self.read(view): found = (found * 7 + x) % 100003
        self.out.append(f'{view.length} {found}')

    def write(self, storage, data): storage.version += 1; storage.data = data

    def grow(self, storage): self.write(storage, [200] * (len(storage.data) % 40 + 13))

    def poke(self, storage): self.write(storage, [(storage.data[0] + 1) % 250, 201, *storage.data[2:]])

    def changed(self, kind, target):
        """What grow, grow_items, poke, wipe or wipe_all does, by the kind of the place."""
        if kind in {'bytes', 'mut bytes'}: self.grow(target)
        elif kind == 'array': self.poke(target)
        elif kind == 'rows':
            count = len(target.data) % 9 + 3
            renew(target)
            target.data = [new_item(210) for _ in range(count)]
        elif kind == 'Inner':
            self.grow(target.fields['a']); self.poke(target.fields['b'])
            target.fields['n'] += 1; target.version += 1
        else:
            for name, part in FIELDS['Rec'].items():
                if part != 'pair': self.changed(part, target.fields[name])
            for part in target.fields['pair'].data: self.changed('Inner', part)

    def place(self, place, env):
        kind, of, *rest = place
        if kind == 'name': return self.followed(env[of])
        if kind == 'made': return self.followed(self.call(of, env))
        owner = self.place(of, env)
        return self.followed(owner.fields[rest[0]]) if kind == 'field' else owner.data[rest[0]]

    def value(self, e, env):
        self.step()
        kind, *a = e
        if kind == 'var': return held.value if isinstance(held := env[a[0]], Moving) else held
        if kind == 'view':
            found = self.place(a[0], env)
            return found if isinstance(found, View) else View(found)
        if kind == 'cut':
            view, by = self.value(a[0], env), self.value(a[1], env)
            return view if by > view.length else View(view.storage, view.start + by, view.length - by, view.version)
        if kind == 'same': return self.value(a[0], env)
        if kind == 'tried':
            view = self.value(a[0], env)
            if a[1] == 4: raise Failed
            return view
        if kind == 'try':
            try: return self.value(a[0], env)
            except Failed: raise Leaves from None
        if kind == 'catch':
            try: return self.value(a[0], env)
            except Failed: return self.value(a[1], env)
        if kind == 'text':
            found = self.place(a[0], env)
            if found.kind == 'Rec': found = found.fields['j']
            return View(found.fields['a' if found.kind == 'Inner' else 'tag'])
        if kind == 'call': return self.call(e, env)
        if kind == 'part': return self.call(a[0], env)[a[1]]
        if kind == 'ref': return Ref(self.place(a[0], env))
        if kind == 'place': return self.place(a[0], env)
        if kind == 'number': return a[0]
        if kind == 'less': return env['n'] - 1
        if kind == 'rest': return env['n'] % a[0]
        if kind == 'length': return self.value(a[0], env).length
        if kind == 'change': self.changed(kind_of(a[0]), self.place(a[0], env)); return 1
        raise ValueError(kind)

    def call(self, e, env):
        function = self.functions[e[1]]
        given = [self.value(x, env) for x in e[2]]
        try: self.block(function['body'], {name: x for (name, _), x in zip(function['parameters'], given)})
        except Returned as result: return result.value
        except Leaves: raise Failed from None

    def block(self, body, env):
        env, deferred = dict(env), []
        try:
            for statement in body: self.statement(statement, env, deferred)
        finally:
            for statement in reversed(deferred): self.statement(statement, env, None)
            for statement in body:  # its arrays and buffers end with the block; one that was not reached is not there
                if statement[0] in {'local', 'own'} and statement[1] in env: env[statement[1]].version += 1

    def statement(self, statement, env, deferred):
        self.step()
        kind, *a = statement
        if kind == 'let': env[a[0]] = self.value(a[1], env)
        elif kind == 'let mut': env[a[0]] = Moving(self.value(a[1], env))
        elif kind == 'set': env[a[0]].value = self.value(a[1], env)
        elif kind == 'local': env[a[0]] = new_bytes(a[2]) if a[1] == 'bytes' else Storage([a[2], a[2] + 1, a[2] + 2, a[2] + 3])
        elif kind == 'open': both = self.value(a[2], env); env[a[0]], env[a[1]] = both['t'], both['u']
        elif kind == 'return': raise Returned(self.value(a[0], env))
        elif kind == 'return two': raise Returned({'t': self.value(a[0], env), 'u': self.value(a[1], env)})
        elif kind == 'if':
            test, yes, no = a
            truth = env['n'] % 2 == 1 if test == 'odd' else env['n'] == 0 if test == 'zero' else env['at'] == test[1] if test[0] == 'at' else test[1]
            self.block(yes if truth else no, env)
        elif kind == 'for':
            for at in range(a[0]): self.block(a[1], {**env, 'at': at})
        elif kind == 'show': self.show(self.value(a[0], env))
        elif kind == 'show ref':
            found = self.place(a[0], env)
            for name in FIELDS[found.kind]: self.show(View(found.fields[name]))
            if found.kind == 'Inner': self.out.append(str(found.fields['n']))
        elif kind == 'change': self.changed(kind_of(a[0]), self.place(a[0], env))
        elif kind == 'element':
            found = self.place(a[0], env)
            data = list(found.data)
            data[a[1]] = a[2] if isinstance(a[2], int) else len(self.read(self.value(a[2], env))) % 200
            self.write(found, data)
        elif kind == 'count': found = self.place(a[0], env); found.fields['n'] += 1; found.version += 1
        elif kind == 'store': found = self.place(a[0], env); found.store((new_inner if found.kind == 'Inner' else new_rec)(a[1]))
        elif kind == 'put':
            # The arguments run in order, then the callee writes first and reads after it.
            targets = [(kind_of(place), self.place(place, env)) for place in a[0]]
            values = [self.value(x, env) for x in a[1]]
            for of, target in targets: self.changed(of, target)
            for x in values: self.out.append(str(x)) if isinstance(x, int) else self.show(x)
        elif kind == 'read':
            values = [self.value(x, env) for x in a[0]]
            if a[1] is not None: self.changed(kind_of(a[1]), self.place(a[1], env))
            for x in values: self.out.append(str(x)) if isinstance(x, int) else self.show(x)
        elif kind == 'each':
            seen = self.value(a[0], env)
            for at in range(min(3, seen.length)):
                self.out.append(str(self.read(seen)[at]))
                self.block(a[1], env)
            if seen.length > 3: self.read(seen)
        elif kind in {'rows', 'rows read'}:
            found = self.place(a[1], env)
            version = found.version
            for one in found.data:
                self.block(a[2], {**env, a[0]: one})
                if found.version != version: self.stale = True; break
        elif kind == 'alias': env[a[0]] = self.place(a[1], env)
        elif kind == 'held': env[a[0]] = Record('Held', t=self.value(a[1], env), u=self.value(a[2], env), own=new_bytes(5), sub=new_inner(9))
        elif kind == 'closure':
            for _ in range(2):
                self.changed(kind_of(a[1]), self.place(a[1], env))
                self.show(self.value(('var', a[0]), env))
        elif kind == 'defer': deferred.append(a[0])
        elif kind == 'link': env[a[0]] = Record('Link', near=Ref(self.place(a[1], env)), far=Ref(self.place(a[2], env)))
        elif kind == 'seen': env[a[0]] = Record('Seen', near=Ref(self.place(a[1], env)), t=self.value(a[2], env))
        elif kind == 'arm': self.block(a[3], {**env, a[0]: self.value(a[1], env)})
        elif kind == 'own': env[a[0]] = new_bytes(a[1])
        elif kind == 'own arm': self.block(a[2], {**env, a[1]: env[a[0]]})
        elif kind == 'replace': env[a[0]].version += 1
        elif kind == 'run':
            for _ in range(2): self.block(a[0], env)
        else: raise ValueError(kind)


# Places: ('name', name, kind), ('field', place, name), ('at', place, index) and ('made', call, kind) ------------------

def kind_of(place):
    if place[0] in {'name', 'made'}: return place[2]
    of = kind_of(place[1])
    return FIELDS[of][place[2]] if place[0] == 'field' else ELEMENT[of]


def steps(place): return 1 + steps(place[1]) if place[0] in {'field', 'at'} else 0


def root_of(place):
    while place[0] in {'field', 'at'}: place = place[1]
    return place[1] if place[0] == 'name' else None


def through_pair(place):
    return place[0] in {'field', 'at'} and (place[0] == 'at' and kind_of(place[1]) == 'pair' or through_pair(place[1]))


def top(place):
    """The root and its first field, or None for the field when the whole record is meant."""
    field = None
    while place[0] in {'field', 'at'}: field, place = place[2] if place[0] == 'field' else field, place[1]
    return place[1], field


# The programs -----------------------------------------------------------------------------------------------------

class Writer:
    """Draws the helpers and the body of the caller as trees that Model runs and Text writes."""

    def __init__(self, seed, hits, moving=False):
        self.moving = moving
        self.random, self.hits = random.Random(seed), hits      # hits: write what a returned view shows
        self.focus = self.random.random() < .7                    # few kinds, many calls: which argument comes back
        self.functions, self.order, self.used = {}, [], set()
        self.inside, self.count, self.depth, self.fails, self.lent = (), 0, 0, False, []

    def name(self, start): self.count += 1; return f'{start}_{self.count}'

    def odds(self, chance): return self.random.random() < chance

    def places(self, env, kinds, mutable=False):
        """All places of these kinds that start at a name."""
        found = []

        def visit(place, kind):
            if kind in kinds: found.append(place)
            for name, part in FIELDS.get(kind, {}).items():
                if part != 'view' or not mutable: visit(('field', place, name), part)
            if kind in ELEMENT:
                for at in (0, 1): visit(('at', place, at), ELEMENT[kind])

        for name, (kind, writable) in env.items():
            if kind in {'view', 'n'} or mutable and not writable: continue
            kind = 'bytes' if kind == 'mut bytes' else kind
            visit(('name', name, kind), kind)
        return found

    def place(self, env, kinds, mutable=False):
        if not mutable and self.odds(.3):  # behind a call that returns a ref
            for kind in {'bytes': ('Inner',), 'array': ('Inner', 'Item'), 'Inner': ('Inner',), 'Item': ('Item',)}.get(self.random.choice(kinds), ()):
                call = self.call(env, kind)
                if not call: continue
                made = 'made', call, kind
                if kind in kinds: return made
                fields = [name for name, part in FIELDS[kind].items() if part in kinds]
                if fields: return 'field', made, self.random.choice(fields)
        by_depth = collections.defaultdict(list)
        for place in self.places(env, kinds, mutable): by_depth[steps(place)].append(place)
        return self.random.choice(by_depth[self.random.choice(sorted(by_depth))]) if by_depth else None

    def call(self, env, result):
        """A call of a helper with this kind of result, or None."""
        names = [name for name in self.order if self.functions[name]['result'] == result and name not in self.inside]
        if not names or self.depth == 4: return None
        self.depth += 1
        try: return self.call_of(names[-1] if self.focus and self.odds(.7) else self.random.choice(names), env)
        finally: self.depth -= 1

    def call_of(self, name, env, again=False, depth=1):
        given, taken = [], set()
        for _, kind in self.functions[name]['parameters']:
            if self.focus and kind in {'view', 'Inner', 'Item', 'bytes'} and self.odds(.8):  # another source for each argument
                if self.inside or kind == 'view' and self.odds(.2):
                    choice = [('var', other) if kind == 'view' else ('place', ('name', other, kind)) for other, (of, _) in env.items() if of == kind]
                else:
                    choice = [('view' if kind == 'view' else 'place', place) for place in self.places(env, ('bytes', 'array') if kind == 'view' else (kind,))]
                choice = [x for x in choice if x not in taken]
                if choice:
                    given.append(self.random.choice(choice))
                    taken.add(given[-1])
                    continue
            if kind == 'n': x = ('less',) if again else ('rest', 3) if 'n' in env and self.odds(.5) else ('number', self.random.randrange(4))
            elif kind == 'view': x = self.view(env, depth + 1)
            else:
                place = self.place(env, ('bytes',), True) if kind == 'mut bytes' else self.place(env, (kind,))
                x = place and ('place', place)
            if x is None: return None
            given.append(x)
        self.used.add(name)
        return 'call', name, tuple(given)

    def view(self, env, depth=0):
        """An expression with a view as its value, or None."""
        kind, names = self.random.random(), [name for name, (of, _) in env.items() if of == 'view']
        if depth > 3: kind *= .35
        if self.focus:
            if self.inside and names and depth > 1 and self.odds(.75): return 'var', self.random.choice(names)
            if self.inside and self.order and depth < 3 and self.odds(.6) and (call := self.call(env, 'view')): return call
            if not self.inside and depth > 1 and self.odds(.8): kind = .3
        more = lambda: self.view(env, depth + 1)
        made = None
        if kind < .2 and names: return 'var', self.random.choice(names)
        if kind < .36:
            place = self.place(env, ('bytes', 'array', 'view') if any(of in {'Held', 'Seen'} for of, _ in env.values()) else ('bytes', 'array'))
            made = place and ('view', place)
        elif kind < .46: made = (view := more()) and ('cut', view, ('number', self.random.randrange(3)))
        elif kind < .49: made = (view := more()) and ('same', view)
        elif kind < .53: made = (place := self.place(env, ('Inner', 'Item', 'Rec'))) and ('text', place)
        elif kind < .60:
            made = self.tried(env, depth + 1)
            if made and self.fails and self.odds(.7): made = 'try', made
            elif made: made = (other := more()) and ('catch', made, other)
        elif kind < .68: made = (call := self.call(env, 'Two')) and ('part', call, self.random.choice('tu'))
        else: made = self.call(env, 'view')
        if made: return made
        if names and self.odds(.7): return 'var', self.random.choice(names)
        places = self.places(env, ('bytes', 'array'))
        return ('view', self.random.choice(places)) if places else None

    def tried(self, env, depth):
        if self.odds(.6) and (call := self.call(env, 'tried')): return call
        view = self.view(env, depth + 1)
        return view and ('tried', view, self.random.randrange(5))

    def ref(self, env, kind):
        if self.odds(.5) and (call := self.call(env, kind)): return call
        place = self.place(env, (kind,))
        return place and (place[1] if place[0] == 'made' else ('ref', place))

    # Helpers

    def result(self, kind, env):
        """The statements that return a result of this kind, or None."""
        if kind == 'Two':
            first, second, a, b = self.view(env, 1), self.view(env, 1), self.name('a'), self.name('b')
            if not first or not second: return None
            if self.odds(.3) and (call := self.call(env, 'Two')): return [('return', call)]
            return [('let', a, first), ('let', b, second), ('return two', ('var', a), ('var', b))]
        made = self.view(env, 1) if kind in {'view', 'tried'} else self.ref(env, kind)
        return made and [('return', made)]

    def several(self):
        """Helpers whose result comes from more than one argument."""
        return [name for name in self.order if self.functions[name]['result'] != 'Two' and len(self.sources(name)) > 1]

    def sources(self, name):
        """The parameters that a result of a helper was seen to come from, over a few runs in the model."""
        found, parameters = set(), self.functions[name]['parameters']
        fresh = {'view': lambda: View(new_bytes(1)), 'bytes': lambda: new_bytes(1), 'mut bytes': lambda: new_bytes(1), 'Inner': lambda: new_inner(1),
                 'Item': lambda: new_item(1), 'Rec': lambda: new_rec(1), 'rows': lambda: Storage([new_item(1), new_item(9)]),
                 'Held': lambda: Record('Held', t=View(new_bytes(1)), u=View(new_bytes(1)), own=new_bytes(1), sub=new_inner(1)),
                 'Link': lambda: Record('Link', near=Ref(new_inner(1)), far=Ref(new_inner(9))),
                 'Seen': lambda: Record('Seen', near=Ref(new_inner(1)), t=View(new_bytes(1)))}
        for n in range(4):
            given = {parameter: n if kind == 'n' else fresh[kind]() for parameter, kind in parameters}
            try: Model(self.functions).block(self.functions[name]['body'], given)
            except Returned as result: value = result.value
            except (Failed, Leaves, TooLong): continue
            for one in value.values() if isinstance(value, dict) else [value]:
                at = reach(one)[0]
                found |= {parameter for parameter, kind in parameters if kind != 'n' and at in reach(given[parameter])}
        return found

    def around(self):
        """A helper that hands its parameters on to another one in another order."""
        names = self.several()
        if not names: return False
        callee = self.random.choice(names)
        kinds = [kind for _, kind in self.functions[callee]['parameters']] + self.random.choice([[], ['view'], ['Inner']])
        self.random.shuffle(kinds)
        parameters, name, result = self.parameters(kinds), self.name('h'), self.functions[callee]['result']
        self.inside, self.fails = {name}, result == 'tried'
        self.functions[name] = {'parameters': parameters, 'result': result, 'body': []}
        env = {parameter: (kind, False) for parameter, kind in parameters}
        call = self.call_of(callee, env, depth=2)
        if call:
            call = 'call', callee, tuple(('var', 'n') if x[0] in {'number', 'rest'} and 'n' in env and self.odds(.7) else x for x in call[2])
            body = [('return', call)]
            if result == 'view' and self.odds(.3): body = [('let', kept := self.name('v'), call), ('return', ('var', kept))]
            if 'n' in env and self.odds(.2) and (early := self.result(result, {x: of for x, of in env.items() if of[0] != 'mut bytes'})): body.insert(0, ('if', 'odd', early, []))
            self.functions[name]['body'] = body
            self.order.append(name)
        else: del self.functions[name]
        self.inside = ()
        return True

    def parameters(self, kinds):
        found = []
        for kind in kinds:
            if kind != 'n': found.append((self.name('p'), kind))
            elif ('n', 'n') not in found: found.append(('n', 'n'))
        return found

    def helper(self):
        """One helper, or two that may call each other."""
        pick = self.random.choice
        if self.focus and self.order and self.odds(.45) and self.around(): return
        result = 'view' if self.focus and self.odds(.6) else pick(['view'] * 4 + ['Inner', 'Item', 'tried', 'Two'])
        recursive = self.odds(.35)
        if self.focus:
            kinds = [pick(['view'] * 5 + ['bytes', 'Inner', 'Inner', 'Inner', 'Item', 'Rec', 'Rec']) if result not in {'Inner', 'Item'} else result
                     for _ in range(self.random.randrange(2, 4))] + ['n'] * self.odds(.7)
        else:
            kinds = [pick({'Item': ['Item', 'rows', 'Rec'], 'Inner': ['Inner', 'Rec']}.get(result, ['view'] * 3 + ['Inner', 'bytes', 'Rec', 'Item']))]
            kinds += [pick(['view', 'view', 'n', 'n', 'Inner', 'bytes', 'mut bytes', 'Rec', 'Held' if self.odds(.3) else 'view']) for _ in range(self.random.randrange(4))]
        if self.moving and self.odds(.3): kinds.append(pick(['Link', 'Seen']))
        self.random.shuffle(kinds := kinds + ['n'] * recursive)
        parameters = self.parameters(kinds)
        names = [self.name('h') for _ in range(2 if recursive and self.odds(.6) else 1)]
        self.fails, self.inside = result == 'tried', set(names)
        for name in names: self.functions[name] = {'parameters': parameters, 'result': result, 'body': []}
        env = {name: (kind, kind == 'mut bytes') for name, kind in parameters}
        bodies = [self.recursion(name, names, result, env) if recursive else self.straight(result, dict(env)) for name in names]
        self.inside = ()
        for name, body in zip(names, bodies):
            if all(bodies): self.functions[name]['body'] = body; self.order.append(name)
            else: del self.functions[name]

    def recursion(self, name, names, result, env):
        shown = {parameter: x for parameter, x in env.items() if x[0] != 'mut bytes'}
        end = self.result(result, shown)
        call = self.call_of(self.random.choice([other for other in names if other != name] or names), env, again=True)
        if not end or not call: return None
        early = self.result(result, shown) if self.odds(.3) else None
        return [('if', 'zero', end, []), *([('if', 'odd', early, [])] if early else []), ('return', call)]

    def straight(self, result, env):
        body, lent = [], {name: x for name, x in env.items() if x[0] == 'mut bytes'}
        if self.moving and self.odds(.7) and (view := self.view({name: x for name, x in env.items() if name not in lent})):
            body.append(('let mut', name := self.name('m'), view)); env[name] = 'view', True
        env = {name: x for name, x in env.items() if name not in lent}  # no result may show a mut parameter
        for _ in range(self.random.randrange(3)):
            if self.moving and self.odds(.4) and (more := self.joined(env, lambda env: [x for x in (self.again(env), self.again(env)) if x])): body.append(more)
            kind = self.random.random()
            if kind < .45:
                if view := self.view(env): body.append(('let', name := self.name('v'), view)); env[name] = 'view', False
            elif kind < .6 and lent: body.append(('change', self.place(lent, ('bytes',), True)))
            elif kind < .75 and (call := self.call(env, 'Two')): body.append(self.opened(env, call))
            elif early := self.result(result, env):
                body.append(('if', 'odd', early, []) if kind < .95 and 'n' in env else ('for', 3, [('if', ('at', self.random.randrange(4)), early, [])]))
            if (again := self.again(env)) and self.odds(.6):
                body.append(('if', 'odd', [again], []) if 'n' in env and self.odds(.6) else ('for', 2, [again]) if self.odds(.4) else again)
        end = self.result(result, env)
        return end and body + end

    def joined(self, env, inner):
        """A record that holds a ref, or a match arm shared by two variants, for the views that move on."""
        places, kind = self.places(env, ('Inner',)), self.random.random()
        if kind < .6 and places:
            of, name = ('Link', self.name('l')) if kind < .35 else ('Seen', self.name('s'))
            second = self.random.choice(places) if of == 'Link' else self.view(env, 1)
            if not second: return None
            env[name], first = (of, False), self.random.choice(places)
            self.lent += [place for place in (first, second) if root_of(place) in {'p', 'q'} and place[0] != 'view']
            return of.lower(), name, first, second, of == 'Seen' and second[0] != 'var' or self.odds(.5)
        names = [name for name, (of, _) in env.items() if of == 'view']
        if not names: return None
        shown, name = ('var', self.random.choice(names)), self.name('t')
        moving = [name for name, (of, moves) in env.items() if of == 'view' and moves]
        first = [('set', self.random.choice(moving), ('var', name))] if moving and self.odds(.7) else []
        return 'arm', name, shown, self.odds(.5), first + inner({**env, name: ('view', False)})

    def owned(self, env, inner):
        """An enum that owns a buffer, borrowed by a shared arm; or another value in its place."""
        names, moving = [name for name, (of, _) in env.items() if of == 'Own'], [name for name, (of, moves) in env.items() if of == 'view' and moves]
        if not names:
            env[name := self.name('o')] = 'Own', True
            return 'own', name, self.random.randrange(1, 100), self.odds(.5)
        owner, name = self.random.choice(names), self.name('d')
        if self.odds(.3): del env[owner]; return 'replace', owner
        first = [('set', self.random.choice(moving), ('view', ('name', name, 'bytes')))] if moving else []
        return 'own arm', owner, name, first + inner({**env, name: ('bytes', False)})

    def closure(self, env):
        """A closure that runs twice and has a mut view of its own."""
        env = {name: (of, moves and of != 'view') for name, (of, moves) in env.items() if name in 'pq' or name[0] in 'aslmvt' and of != 'Inner'}
        fails, self.fails = self.fails, False
        try:
            if not (view := self.view(env, 1)): return None
            env[name := self.name('m')] = 'view', True
            body = [('let mut', name, view)]
            body += [x for _ in range(self.random.randrange(1, 4)) if (x := self.again(env) if self.odds(.6) else self.written(env))]
            body = [x for x in body if 'try ' not in Text(self.functions).statement(x)] + [('show', ('var', name))]
        finally: self.fails = fails
        return ('run', body) if body[0][0] == 'let mut' else None

    def opened(self, env, call):
        names = self.name('t'), self.name('t')
        for name in names: env[name] = 'view', False
        return 'open', *names, call

    # The caller

    def written(self, env):
        """One statement that writes, or None."""
        kind, place = self.random.random(), lambda *kinds: self.place(env, kinds, True)
        view = lambda: self.view(env, 1)
        if kind < .45:
            at = place('bytes', 'array')
            if not at or kind < .3 or through_pair(at): return at and ('change', at)
            value = self.random.randrange(100, 190) if kind < .4 else view()
            return value and ('element', at, self.random.randrange(3), value)
        if kind < .5: return (at := place('Inner')) and ('count', at)
        if kind < .55:
            at = place('Inner', 'Inner', 'Rec')
            return ('store', at, self.random.randrange(20)) if at and (at[0] == 'field' or at[0] == 'name' and at[1] in 'pq' and self.local) else None
        if kind < .62: return (at := place('Inner', 'Rec', 'rows')) and ('change', at)
        if kind < .72: return (at := place('bytes', 'array', 'Inner')) and (x := view()) and ('put', (at,), (x,))
        if kind < .8: return (at := place('bytes')) and (x := view()) and ('read', (x,), at)
        if kind < .93:
            at, x, other = place('bytes'), view(), place('bytes', 'array', 'Inner')
            count = ('change', other) if other and self.odds(.7) else ('length', self.view(env, 2))
            return at and x and count[1] and ('put', (at,), (x, count))
        first, second, x, y = place('bytes'), place('bytes'), view(), view()
        return ('put', (first, second), (x, y)) if first and second and first != second and x and y else None

    def read(self, env):
        kind = self.random.random()
        refs = [(name, of) for name, (of, writable) in env.items() if of in {'Inner', 'Item'} and not writable]
        names = [name for name, (of, _) in env.items() if of == 'view']
        if refs and kind < .45: return 'show ref', ('name', *self.random.choice(refs))
        if names and kind < .85: return 'show', ('var', self.random.choice(names))
        return (view := self.view(env, 1)) and ('show', view)

    def bound(self, env):
        kind, name = self.random.random(), self.name('v')
        if kind > .92: return (call := self.call(env, 'Two')) and self.opened(env, call)
        of = 'view' if kind < .72 else self.random.choice(['Inner', 'Item'])
        made = self.view(env) if of == 'view' else self.ref(env, of)
        moves = self.moving and of == 'view' and self.odds(.7)
        if made: env[name] = of, moves
        return made and ('let mut' if moves else 'let', name, made)

    def again(self, env):
        """An assignment of one of the mut views, or None."""
        names = [name for name, (of, moves) in env.items() if of == 'view' and moves] if self.moving else []
        if not names: return None
        name = self.random.choice(names)
        held = self.places({name: x for name, x in env.items() if x[0] in {'Link', 'Seen'}}, ('bytes', 'array'))
        view = ('cut', ('var', name), ('number', 1)) if self.odds(.3) else ('view', self.random.choice(held)) if held and self.odds(.5) else self.view(env, 1)
        return view and ('set', name, view)

    def statements(self, env, count, depth):
        found = [self.statement(env := dict(env) if at == 0 else env, depth) for at in range(count)]
        return [statement for statement in found if statement]

    def statement(self, env, depth):
        if self.moving:
            if self.odds(.3) and (again := self.again(env)): return again
            if self.odds(.12): return self.owner(env)
        kind = self.random.random()
        if kind < .3: return self.bound(env)
        if kind < .55: return self.written(env)
        if kind < .75: return self.read(env)
        if depth == 2: return None
        kind, names = self.random.random(), [name for name, (of, _) in env.items() if of == 'view']
        block = lambda more={}: self.statements({**env, **more}, self.random.randrange(1, 4), depth + 1)
        if kind < .12: return 'if', ('is', self.odds(.6)), block(), block()
        if kind < .27: return 'for', 2, block()
        if kind < .5: return (view := self.view(env, 1)) and ('each', view, block())
        if kind < .66:
            place, name, writable = self.place(env, ('rows',), True), self.name('e'), self.odds(.75)
            return place and ('rows' if writable else 'rows read', name, place, block({name: ('Item', writable)}))
        if kind < .76:
            place = self.place(env, ('Inner',), True)
            if not place or place[0] == 'name': return None
            env[name := self.name('m')] = 'Inner', True
            return 'alias', name, place
        place = self.place(env, ('bytes',), True)
        if not names: return None
        view = 'var', self.random.choice(names)
        if kind < .9: return 'defer', ('show', view) if self.odds(.7) or not place else ('put', (place,), (view,))
        return ('closure', view[1], place) if place and place[0] != 'name' and root_of(place) == 'p' else None

    def neighbour(self, place):
        """A view of another place behind the same name."""
        root = place
        while root[0] in {'field', 'at'}: root = root[1]
        found = [other for other in self.places({root[1]: (root[2], True)}, ('bytes', 'array')) if other != place]
        return 'view', self.random.choice(found or [place])

    def returned(self, env):
        """Keep what a helper returns, write one of its sources, and read it."""
        names, made, kind = self.several(), None, 'view'
        deep = [name for name in names if any(f"'{other}'" in str(self.functions[name]['body']) for other in self.order
                                              if other != name and self.functions[other]['parameters'] is not self.functions[name]['parameters'])]
        if names and self.odds(.8):  # the parameters of the callee cross those of the caller
            name = self.random.choice(deep if deep and self.odds(.75) else names)
            one = {root: x for root, x in env.items() if root == 'p' or x[0] == 'Held'}
            kind = self.functions[name]['result']
            for _ in range(3): made = made or self.call_of(name, one if self.odds(.8) else env)
        if not made:
            kind = self.random.choice(['view'] * 15 + ['Inner', 'Item', 'tried'])
            made = self.call(env, kind)
        if made and kind == 'tried': made, kind = ('try', made), 'view'
        if not made: made, kind = self.view(env), 'view'
        if not made: return []
        place = self.target(env, made)
        of, name, chance = kind_of(place), self.name('v'), self.random.random()
        if kind == 'view':
            if chance < .25: return [self.write_beside(place, made)]
            if chance < .33 and of in {'bytes', 'array', 'Inner'}: return [('put', (self.place(env, ('bytes',), True),), (made, ('change', place)))]
            if chance < .43 and of in {'bytes', 'array', 'Inner'}:
                both = [made, self.neighbour(place)]
                if self.odds(.3): both.reverse()
                return [('read', tuple(both), place) if of != 'Inner' and self.odds(.65) else ('read', (*both, ('change', place)), None)]
            if chance < .53: return [('each', made, [self.write_beside(place)])]
        first = self.view(env, 1) if self.moving and kind == 'view' and self.odds(.8) else None
        body, read = [('let mut', name, first), ('set', name, made)] if first else [('let', name, made)], ('show', ('var', name)) if kind == 'view' else ('show ref', ('name', name, kind))
        if kind == 'view':
            if chance < .60:
                other = self.random.choice([('cut', ('var', name), ('number', 1)), ('same', ('var', name)),
                                            self.call({**env, name: ('view', False)}, 'view') or ('var', name)])
                name = self.name('v')
                body, read = [*body, ('let', name, other)], ('show', ('var', name))
            if chance < .66: return [*body, ('each', ('var', name), [self.write_beside(place)])]
            if chance < .75: return [*body, self.write_beside(place, ('var', name))]
            if chance < .78: return [*body, ('defer', read), self.write_beside(place)]
            if chance < .82 and root_of(place) == 'p' and of != 'Item': return [*body, ('closure', name, place)]
        body += [self.write_beside(place), read]
        return [('for', 2, body)] if chance > .95 else body

    def target(self, env, made):
        """The place to write: often what the model says that the result shows, else near the arguments."""
        everything = self.places({root: ('Rec', True) for root in 'pq'}, ('bytes', 'array'))
        if self.hits and self.odds(.85):
            model, start = Model(self.functions), {'p': new_rec(1), 'q': new_rec(90)}
            try:
                shown = reach(model.value(made, start))
                exact = [place for place in everything if model.place(place, start) in shown]
                if exact: return self.random.choice(exact)
            except (Failed, Leaves, TooLong, KeyError): pass  # a view of the record c, that is not built here
        near = []

        def visit(e):
            if e[0] in {'view', 'place', 'ref'} and isinstance(e[1], tuple):
                if root_of(e[1]) is not None and kind_of(e[1]) != 'view': near.append(e[1])
            for part in e:
                if isinstance(part, tuple) and part: visit(part)

        visit(made)
        whole = [place for place in near if place[0] == 'name' and place[1] in {'p', 'q'}]
        near = self.places({whole[0][1]: ('Rec', True)}, ('bytes', 'array')) if whole and self.odds(.6) else [place for place in near if place[0] != 'name']
        if not near or self.odds(.1): return self.place(env, ('bytes', 'array'), True)
        place = self.random.choice(near)
        kind = kind_of(place)
        return ('field', place, self.random.choice(list(FIELDS[kind]))) if kind in {'Inner', 'Item'} and self.odds(.7) else place

    def write_beside(self, place, view=None):
        """Write a place, with this view in the same call or alone."""
        kind, chance = kind_of(place), self.random.random()
        if kind == 'Item': return 'element', ('field', place, 'tag'), 1, 150
        if kind in {'rows', 'Rec'}: return 'change', place
        if view and chance < .8:
            if kind == 'bytes' and chance < .3: return 'read', (view,), place
            return 'put', (place,), (view, ('length', view)) if kind == 'bytes' and chance < .4 else (view,)
        if view and view[0] == 'var' and kind != 'Inner' and chance < .95:
            both = [view, self.neighbour(place)]
            if self.odds(.3): both.reverse()
            return 'read', tuple(both), place
        if kind != 'Inner' and chance < .3 and not through_pair(place): return 'element', place, 1, 150
        if kind == 'Inner' and place[0] == 'field' and chance < .3: return 'store', place, 7
        return 'change', place

    def through(self, env):
        """A view set to what a record with a ref refers to, or in a shared arm; then a write of that or of its neighbour."""
        place, view, m = self.random.choice(self.places({'p': env['p']}, ('Inner',))), self.view({'q': env['q']}, 1), self.name('m')
        shown = 'field', place, self.random.choice('ab')
        # With more names, what the last assignment of a round sets reaches the first one rounds later.
        names = [m, *(self.name('m') for _ in range(self.random.randrange(1, 3) if self.odds(.3) else 0))]
        if self.odds(.6):
            of, name = self.random.choice([('Link', self.name('l')), ('Seen', self.name('s'))])
            second = self.random.choice(self.places({'q': env['q']}, ('Inner',))) if of == 'Link' else ('view', shown)
            made = [(of.lower(), name, place, second, True)]
            field = 'near' if of == 'Link' or self.odds(.5) else 't'
            sets = [('set', names[-1], ('view', ('field', ('name', name, of), 't') if field == 't' else ('field', ('field', ('name', name, of), field), shown[2])))]
        else:
            made, t = [('let', name := self.name('v'), ('view', shown))], self.name('t')
            sets = [('arm', t, ('var', name), self.odds(.5), [('set', names[-1], ('var', t))])]
        if names[1:]:
            made += [('let mut', name, self.view({'q': env['q']}, 1) or ('view', shown)) for name in names[1:]]
            sets = [('for', len(names) + 1, [('set', name, ('var', after)) for name, after in zip(names, names[1:])] + sets)]
        write = self.write_beside(shown if self.odds(.6) else self.neighbour(shown)[1], ('var', m) if self.odds(.3) else None)
        body = made + sets
        if self.odds(.3): body = [('if', ('is', self.odds(.7)), body, [])]
        elif self.odds(.3): body = [('for', 2, body)]
        return [('let mut', m, view or ('view', shown)), *body, write, ('show', ('var', m))]

    def moved(self, env):
        """Views that move on: a few owners, one or two mut views, steps that set, read and write, and a last read."""
        if self.odds(.25): return self.through(env)
        body, step = [], lambda env, depth: self.step(env, depth)
        for _ in range(self.random.randrange(3)): body.append(self.owner(env))
        for _ in range(self.random.randrange(1, 3)):
            if view := self.view(env, 1): body.append(('let mut', name := self.name('m'), view)); env[name] = 'view', True
        body += [x for x in (step(env, 0) for _ in range(self.random.randrange(2, 6))) if x]
        return body + [('show', ('var', name)) for name, (of, moves) in env.items() if of == 'view' and moves and self.odds(.8)]

    def inner(self, env, depth):
        body, name = [], self.name('m')
        if self.odds(.2):  # storage of this block, for a view of this block or for one that outlives it
            body.append(self.owner(env))
            _, owner, of, _ = body[0]
            if self.odds(.7):
                body.append(('let mut', name, self.view(env, 1) or ('view', ('name', owner, of))))
                env[name] = 'view', True
            else: name = self.random.choice([name for name, (kind, moves) in env.items() if kind == 'view' and moves])
            body.append(('set', name, ('view', ('name', owner, of))))
        return body + [x for x in (self.step(env, depth) for _ in range(self.random.randrange(1, 4))) if x]

    def owner(self, env):
        env[name := self.name('a')] = of, _ = self.random.choice(['array', 'bytes']), True
        return 'local', name, of, self.random.randrange(1, 100)

    def step(self, env, depth):
        kind, names = self.random.random(), [name for name, (of, moves) in env.items() if of == 'view' and moves]
        inner = lambda: self.inner(dict(env), depth + 1)
        if self.odds(.25):
            more = self.random.choice([self.joined, self.joined, self.owned, self.owned, lambda env, _: self.closure(env)])
            return more(env, lambda env: self.inner(env, depth + 1) if depth < 2 else [])
        if kind < .35 or not names: return self.again(env)
        if kind < .47: return 'show', ('var', self.random.choice(names))
        if kind < .55: return self.write_beside(self.random.choice(self.lent), ('var', self.random.choice(names))) if self.lent and self.odds(.6) else self.written(env)
        if kind < .60: return self.owner(env)
        if kind < .64: return self.bound(env)
        if kind < .68: return 'defer', ('show', ('var', self.random.choice(names)))
        if depth == 2: return self.again(env)
        if kind < .80: return 'for', self.random.randrange(1, 4), inner()
        if kind < .92: return 'if', ('is', self.odds(.5)), inner(), inner()
        return 'each', ('var', self.random.choice(names)), inner()

    def body(self):
        for _ in range(self.random.randrange(3 if self.focus else 2, 6)): self.helper()
        self.fails, self.local = True, self.odds(.5)
        env, body = {'p': ('Rec', True), 'q': ('Rec', True)}, []
        if self.odds(.25):  # a record that holds two views
            names = self.name('d'), self.name('d')
            body = [('let', name, self.view({'q': ('Rec', True)}, 1)) for name in names]
            body.append(('held', 'c', *(('var', name) for name in names)))
            env['c'] = 'Held', True
        if self.moving and self.odds(.7): return body + self.moved(env)
        if self.focus and self.odds(.85): return body + self.returned(env)
        body += self.statements(env, self.random.randrange(2), 1)
        inner = dict(env)
        core = [self.bound(inner)] + ([self.bound(inner)] if self.odds(.35) else [])
        new = [(name, of) for name, (of, _) in inner.items() if name not in env]
        core += [('each', ('var', new[0][0]), [x for x in (self.written(inner), self.written(inner)) if x])] if new and new[0][1] == 'view' and self.odds(.15) else [self.written(inner)]
        core += [('show', ('var', name)) if of == 'view' else ('show ref', ('name', name, of)) for name, of in new if self.odds(.7)]
        core, chance = [x for x in core if x], self.random.random()
        body += [('for', 2, core)] if chance < .1 else [('if', ('is', True), core, [])] if chance < .15 else core
        return body + (self.statements(env, self.random.randrange(1, 4), 0) if self.odds(.35) else [])


class Text:
    """The source of a program."""

    def __init__(self, functions): self.functions, self.count = functions, 0

    def place(self, place):
        kind, of, *rest = place
        if kind == 'name': return of
        if kind == 'made': return self.value(of)
        return f'{self.place(of)}.{rest[0]}' if kind == 'field' else f'{self.place(of)}[{rest[0]}]'

    def change(self, place):
        name = {'bytes': 'grow', 'array': 'poke', 'Inner': 'wipe', 'Rec': 'wipe_all', 'rows': 'grow_items'}[kind_of(place)]
        return f'{name}(mut {self.place(place)})'

    def value(self, e):
        kind, *a = e
        if kind == 'var': return a[0]
        if kind == 'view':
            of, text = kind_of(a[0]), self.place(a[0])
            simple = root_of(a[0]) is not None and '[' not in text
            if of == 'view': return text if root_of(a[0]) == 'c' or root_of(a[0])[0] == 's' else f'view({text})'  # a ref shows its view through view()
            if of == 'bytes' and (len(text) % 3 or not simple): return f'view({text})'
            return text + ('[0..]' if simple else '[0..4]')
        if kind in {'cut', 'same'}: return f'{kind}({", ".join(map(self.value, a))})'
        if kind == 'tried': return f'tried({self.value(a[0])}, {a[1]})'
        if kind == 'try': return 'try ' + self.value(a[0])
        if kind == 'catch': return f'({self.value(a[0])} catch {self.value(a[1])})'
        if kind == 'text': return f'Shown.text({self.place(a[0])})'
        if kind == 'call':
            of = [kind for _, kind in self.functions[a[0]]['parameters']]
            return f"{a[0]}({', '.join('mut ' * (kind == 'mut bytes') + self.value(x) for x, kind in zip(a[1], of))})"
        if kind == 'part': return f'{self.value(a[0])}.{a[1]}'
        if kind == 'ref': return 'ref ' + self.place(a[0])
        if kind == 'place': return self.place(a[0])
        if kind == 'number': return str(a[0])
        if kind == 'less': return 'n - 1'
        if kind == 'rest': return f'n % {a[0]}'
        if kind == 'length': return f'{self.value(("cut", a[0], ("number", 0)))}.len'
        return self.change(a[0])

    def block(self, body, depth): return '\n'.join(self.statement(x, depth) for x in body)

    def statement(self, statement, depth=0):
        kind, *a = statement
        self.count += 1
        number, pad = self.count, '    ' * depth
        inside = lambda body: f'{{\n{self.block(body, depth + 1)}\n{pad}}}'
        if kind == 'let': text = f'let {a[0]} = {self.value(a[1])}'
        elif kind == 'let mut': text = f'mut {a[0]} = {self.value(a[1])}'
        elif kind == 'set': text = f'{a[0]} = {self.value(a[1])}'
        elif kind == 'local': text = f'mut {a[0]} = ' + (f'try bytes({a[2]})' if a[1] == 'bytes' else f'[4]u8 {{ {a[2]}, {a[2] + 1}, {a[2] + 2}, {a[2] + 3} }}')
        elif kind == 'open': text = f'let Two {{ t: {a[0]}, u: {a[1]} }} = {self.value(a[2])}'
        elif kind == 'return': text = f'return {self.value(a[0])}'
        elif kind == 'return two': text = f'return Two {{ t: {self.value(a[0])}, u: {self.value(a[1])} }}'
        elif kind == 'if':
            test = {'odd': 'n % 2 == 1', 'zero': 'n == 0'}.get(a[0]) or (f'at == {a[0][1]}' if a[0][0] == 'at' else f'p.z.len == {4 if a[0][1] else 5}')
            text = f'if {test} {inside(a[1])}' + (f' else {inside(a[2])}' if a[2] else '')
        elif kind == 'for': text = f"for {'at' if 'at ==' in (body := inside(a[1])) else '_'} in 0..{a[0]} {body}"
        elif kind == 'show': text = f'show({self.value(a[0])})'
        elif kind == 'show ref': text = f'show_{kind_of(a[0]).lower()}({self.place(a[0])})'
        elif kind == 'change': text = f'let _w{number} = {self.change(a[0])}'
        elif kind == 'element': text = f'{self.place(a[0])}[{a[1]}] = ' + (str(a[2]) if isinstance(a[2], int) else f'({self.value(("cut", a[2], ("number", 0)))}.len % 200) as u8')
        elif kind == 'count': text = f'{self.place(a[0])}.n += 1'
        elif kind == 'store': text = f'{self.place(a[0])} = try {kind_of(a[0]).lower()}({a[1]})'
        elif kind == 'put':
            name = 'put_two' if len(a[0]) == 2 else 'put_count' if len(a[1]) == 2 else {'bytes': 'put', 'array': 'put_array', 'Inner': 'put_inner'}[kind_of(a[0][0])]
            text = f"{name}({', '.join(['mut ' + self.place(x) for x in a[0]] + [self.value(x) for x in a[1]])})"
        elif kind == 'read':
            name = 'read_count' if a[1] is None else 'put_last' if len(a[0]) == 1 else 'read_put' if kind_of(a[1]) == 'bytes' else 'read_poke'
            text = f"{name}({', '.join([self.value(x) for x in a[0]] + ['mut ' + self.place(x) for x in a[1:] if x])})"
        elif kind == 'each':
            head = f'{pad}    if c{number} == 3 {{ break }}\n{pad}    c{number} += 1\n{pad}    print(x{number})\n'
            text = f'mut c{number} = 0\n{pad}for x{number} in {self.value(a[0])} {{\n{head}{self.block(a[1], depth + 1)}\n{pad}}}'
        elif kind == 'rows': text = f'for mut {a[0]} in {self.place(a[1])} {inside(a[2])}'
        elif kind == 'rows read': text = f'for {a[0]} in {self.place(a[1])}[0..] {inside(a[2])}'
        elif kind == 'alias': text = f'let {a[0]} = mut {self.place(a[1])}'
        elif kind == 'held': text = f'mut {a[0]} = Held {{ t: {self.value(a[1])}, u: {self.value(a[2])}, own: try bytes(5), sub: try inner(9) }}'
        elif kind == 'closure': text = f'twice(fn [copy {a[0]}, mut {root_of(a[1])}]() {{ let _z = {self.change(a[1])} show({a[0]}) }})'
        elif kind in {'link', 'seen'}:
            of, second = kind.capitalize(), self.place(a[2]) if kind == 'link' else self.value(a[2])
            parts = ('near: ref ', 'far: ref ') if kind == 'link' else ('near: ref ', 't: ')
            text = f'let {a[0]} = ' + (f'{kind}({self.place(a[1])}, {second})' if a[3] else f'{of} {{ {parts[0]}{self.place(a[1])}, {parts[1]}{second} }}')
        elif kind == 'arm':
            made = f'Piece.Word({self.value(a[1])})' if a[2] else f'Piece.Line {{ count: 1, text: {self.value(a[1])} }}'
            text = f'let k{number} = {made}\n{pad}match k{number} {{ Piece.Word({a[0]}), Piece.Line {{ text: {a[0]}, count: _ }} {inside(a[3])} Piece.Blank {{ }} }}'
        elif kind == 'own': text = f'mut {a[0]} = ' + (f'Own.One(try bytes({a[1]}))' if a[2] else f'Own.Two {{ count: 1, data: try bytes({a[1]}) }}')
        elif kind == 'own arm': text = f'match borrow {a[0]} {{ Own.One({a[1]}), Own.Two {{ count: _, data: {a[1]} }} {inside(a[2])} Own.None {{ }} }}'
        elif kind == 'replace': text = f'{a[0]} = Own.None'
        elif kind == 'run':
            read, written = names_of(a[0], self.functions)
            taken = [('mut ' if name in written else 'copy ' if name[0] in 'mvt' else 'ref ') + name for name in sorted(read | written)]
            text = f"twice(fn [{', '.join(taken)}]() {inside(a[0])})"
        else: text = f'defer {self.statement(a[0])}'
        return pad + text


def names_of(body, functions):
    """The names from outside that statements read, and those that they write."""
    read, written, bound = set(), set(), {statement[1] for statement in body if statement[0] in {'let', 'let mut'}}

    def visit(e):
        if not isinstance(e, (tuple, list)) or not e: return
        if e[0] == 'var': read.add(e[1])
        if e[0] == 'name': read.add(e[1])
        lent = [e[1]] if e[0] in {'change', 'element', 'count', 'store'} else e[1] if e[0] == 'put' else [e[2]] if e[0] == 'read' and e[2] else []
        if e[0] == 'call': lent = [x[1] for x, (_, kind) in zip(e[2], functions[e[1]]['parameters']) if kind == 'mut bytes']
        written.update(map(root_of, lent))
        for part in e: visit(part)

    visit(body)
    return read - written - bound, written - bound


def fields_apart(body):
    """Whether no view of these statements shows a field that one of them writes."""
    shown, written = set(), []

    def visit(e, own, outer=False):
        if not isinstance(e, (tuple, list)) or not e: return True
        # These lend whole records, or hold all that an argument names: a record of views does too.
        if e[0] in {'rows', 'rows read', 'alias', 'closure', 'held', 'open', 'part', 'catch', 'local',
                    'link', 'seen', 'arm', 'own', 'own arm', 'replace', 'run'} or e[0] == 'change' and not outer: return False
        if e[0] in {'view', 'text', 'ref', 'place', 'show ref'}: shown.add(top(e[1]))
        if e[0] in {'change', 'element', 'count', 'store'}: own.append(top(e[1]))
        elif e[0] == 'put': own += map(top, e[1])
        elif e[0] == 'read' and e[2]: own.append(top(e[2]))
        return all([visit(part, own) for part in e if isinstance(part, (tuple, list))])

    def statements(body):
        for statement in body:
            own = []
            blocks = [part for part in statement if isinstance(part, list)]
            if not visit(tuple(part for part in statement if not isinstance(part, list)), own, True): return False
            if len(own) != len(set(own)) or not all(map(statements, blocks)): return False
            written.extend(own)
        return True

    if not statements(body) or not written: return False
    return not any(root == other and None in {field, second} or (root, field) == (other, second)
                   for root, field in written for other, second in shown)


class Program:
    """One seed: its source, what the model prints, and what is true of its views."""

    def __init__(self, seed, moving=False):
        wanted = ('apart', 'stale', 'right', 'stale')[seed % 4]
        for attempt_number in range(40):
            writer = Writer(seed * 1000 + attempt_number, wanted == 'stale', moving)
            body, model = writer.body(), Model(writer.functions)
            lends = any(kind == 'mut bytes' for name in writer.used for _, kind in writer.functions.get(name, {'parameters': ()})['parameters'])
            try: model.block(body, {'p': new_rec(1), 'q': new_rec(90)})
            except (Failed, Leaves): model.out.append('failed')
            except TooLong: continue
            self.stale, self.apart = model.stale, not model.stale and fields_apart(body) and not lends
            self.writer, self.output = writer, ''.join(line + '\n' for line in model.out)
            if self.stale == (wanted == 'stale') and (wanted != 'apart' or self.apart): break
        text = Text(writer.functions)
        helpers = [f"fn {name}({', '.join(f'{x}: {PARAMETER[kind]}' for x, kind in of['parameters'])}) -> {RESULT[of['result']]} {{\n"
                   f"{text.block(of['body'], 1)}\n}}\n" for name in writer.order if name in writer.used for of in [writer.functions[name]]]
        start = 'fn go() -> Error!void {\n    mut p = try rec(1)\n    mut q = try rec(90)\n'
        if not writer.local: start += '    try work(mut p, mut q)\n}\nfn work(p: mut Rec, q: mut Rec) -> Error!void {\n'
        self.source = HEAD + MORE * moving + ''.join(helpers) + start + text.block(body, 1) + '\n}\nfn main() { go() catch { print("failed") } }\n'


def examine(seed, backends=tuple(BACKENDS), moving=False):
    """(what happened, the finding or None) for one seed."""
    program = Program(seed, moving)
    refused = REFUSED | SCOPED if any(name in program.source for name in (' a_', ' o_', ' l_', ' s_')) else REFUSED
    with tempfile.TemporaryDirectory() as work:
        code, message, typed = check(program.source, work)
        if typed is None:
            if code == 'crash' and 'budget exhausted' in message: return 'too deep for the replay of the IR', None  # it says so and stops
            if code not in refused: return 'refused', f'unexpected refusal: {code} {message}'
            return 'refused ' + code, f'a program that writes no field it shows is refused: {code} {message}' if program.apart and code not in SCOPED else None
        if program.stale: return 'accepted', 'a view is read after its storage was written: accepted'
        for backend in backends:
            found = attempt(backend, typed, work)
            if found != program.output: return 'accepted', f'{backend} prints {found!r}, the model {program.output!r}'
    return 'accepted, fields apart' if program.apart else 'accepted, any fields', None


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--seeds', default='0:200', help='START:STOP')
    parser.add_argument('--seed', type=int, help='print one program, what the model prints and the finding')
    parser.add_argument('--jobs', type=int, default=1)
    parser.add_argument('--moving', action='store_true', help='with views that are set again')
    given = parser.parse_args()
    if given.seed is not None:
        program = Program(given.seed, given.moving)
        print(program.source, '\nmodel:', 'stale' if program.stale else repr(program.output), examine(given.seed, moving=given.moving))
        return 0
    seeds = range(*map(int, given.seeds.split(':')))
    counts, findings = collections.Counter(), 0
    with ProcessPoolExecutor(given.jobs) as pool:
        for seed, (what, finding) in zip(seeds, pool.map(functools.partial(examine, moving=given.moving), seeds, chunksize=4)):
            counts[what] += 1
            if finding:
                findings += 1
                print(f'seed {seed}: {finding[:600]}', flush=True)
    print(dict(sorted(counts.items())), 'findings', findings)
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
