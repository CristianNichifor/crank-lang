"""Random calls that lend fields of one record together, some as mut, against a model of storages.

SPEC.md ("Disjoint field borrows"): arguments of one call may name fields of one record whose paths diverge,
also when a field is a reference or a view. A seed gives a few helpers that write through their mut parameters
between reads of the others (numbers, records, buffers that grow or are freed), and calls that pass fields of a
record, of a record around it, what its references show, whole records and the locals behind the references.

The model runs the same statements on a tree of storages and shares nothing with the compiler. An argument is
the storage that it names, also through a reference.

- an accepted call lends storage as mut that another argument, or a ref that is read later, reaches: a finding.
- a refused program that lends as mut only fields apart from every other argument, all of one record: a finding.
- a crash of the compiler, or a refusal that is not about borrowing: a finding.
- an accepted program must print what the model prints: on the interpreter, native with AddressSanitizer and
  UBSan, a native release build, Clang Wasm and Direct Wasm.

    python3 tools/checks/field_arguments.py --seeds 0:300 --jobs 2
    python3 tools/checks/field_arguments.py --seed 17
"""
import argparse
import collections
import random
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.checks.ownership_programs import BACKENDS, attempt, check  # noqa: E402

REFUSED = {'E112', 'E172', 'E715'}
RECORDS = {'Env': {'n': 'u64', 'm': 'u64', 'b': 'Buffer(u64)'},
           'Out': {'v': 'u64', 'buf': 'Buffer(u64)'},
           'In': {'out': 'Out', 'k': 'u64'},
           'St': {'out': 'Out', 'env': 'ref Env', 'at': 'u64', 'text': '[]u64', 'num': 'u64', 'inner': 'In', 'other': 'ref Env', 'mark': 'ref u64'},
           'Nest': {'st': 'St', 'last': 'u64', 'own': 'Out', 'env': 'ref Env'}}
HEAD = 'import "base:mem"\n' + ''.join(
    f'type {name} {{ {", ".join(f"{field}: {ty}" for field, ty in fields.items())} }}\n' for name, fields in RECORDS.items()) + '''
fn new_env(n: u64) -> mem.Error!Env {
    mut heap = system_allocator()
    return Env { n, m: n + 1, b: try buffer.fill(mut heap, 3, n + 2) }
}
fn new_out(v: u64) -> mem.Error!Out {
    mut heap = system_allocator()
    return Out { v, buf: try buffer.fill(mut heap, 2, v + 1) }
}
'''


class Storage:
    """A number, or a place with parts: fields by name, elements by index."""

    def __init__(self, value=None, parts=None): self.value, self.parts = value, parts

    def inside(self): return [self, *(at for part in self.parts.values() if not isinstance(part, Link) for at in part.inside())] if self.parts else [self]


class Link:
    """What a reference or a view field holds."""

    def __init__(self, to): self.to = to


def number(n): return Storage(n)
def numbers(values): return Storage(parts=dict(enumerate(map(number, values))))
def new_env(n): return Storage(parts={'n': number(n), 'm': number(n + 1), 'b': numbers([n + 2] * 3)})
def new_out(v): return Storage(parts={'v': number(v), 'buf': numbers([v + 1] * 2)})
def overlap(a, b): return bool({*map(id, a.inside())} & {*map(id, b.inside())})


def follow(place, path):
    for step in path:
        place = place.parts[step]
        if isinstance(place, Link): place = place.to
    return place


def places(ty, text, path=(), fixed=False, held=None):
    """(type, text, path in the model, read only, path up to the first index or reference) of all places in a value."""
    held = path if held is None else held
    yield ty, text, path, fixed, held
    if ty in RECORDS:
        for field, inner in RECORDS[ty].items():
            link = inner.startswith(('ref ', '[]'))
            yield from places(inner.removeprefix('ref '), f'{text}.{field}', (*path, field), fixed or link, None if held == path and not fixed else held)
    elif ty in {'Buffer(u64)', '[]u64'}:
        yield 'u64', f'{text}[1]', (*path, 1), fixed, held


def views(ty, text): return text if ty == '[]u64' else f'view({text})'


class Helper:
    """A function that mixes writes through its mut parameters with reads of all of them."""

    def __init__(self, rng, name, parameters):
        self.name, self.parameters, self.steps, lines = name, parameters, [], []
        every = [(mode, *place) for at, (mode, ty) in enumerate(parameters) for place in places(ty, f'p{at}', (at,))]
        reads = [(text, path) for _, ty, text, path, _, _ in every if ty == 'u64']
        targets = [(ty, text, path) for mode, ty, text, path, fixed, _ in every if mode == 'mut' and not fixed and ty in {'u64', 'Buffer(u64)'}]
        for _ in range(rng.randint(3, 7)):
            read, source = rng.choice(reads)
            if targets and rng.random() < 0.7:
                ty, text, target = rng.choice(targets)
                what = 'set' if ty == 'u64' else rng.choice(('push', 'renew')) if len(target) > 1 else 'push'  # a parameter gets no other owner
                lines.append({'set': f'{text} = ({text} + {read}) % 1000', 'push': f'for i in 0..9 {{ try buffer.push(mut {text}, {read} + i as u64) }}',
                              'renew': f'{text} = try buffer.fill(mut heap, 2, {read} + 1)'}[what])
                self.steps.append((what, target, source))
            else:
                lines.append(f'print({read} + 0)')
                self.steps.append(('print', None, source))
        shown = ', '.join(f'p{at}: {"" if mode == "value" else mode + " "}{ty}' for at, (mode, ty) in enumerate(parameters))
        self.source = f'fn {name}({shown}) -> mem.Error!void {{\n    mut heap = system_allocator()\n' + ''.join(f'    {line}\n' for line in lines) + '}\n'

    def run(self, given, out):
        frame = Storage(parts={at: Link(place) for at, place in enumerate(given)})
        for what, target, source in self.steps:
            read = follow(frame, source).value
            if what == 'print': out.append(str(read)); continue
            place = follow(frame, target)
            if what == 'set': place.value = (place.value + read) % 1000
            elif what == 'renew': place.parts = numbers([read + 1] * 2).parts
            else:
                for i in range(9): place.parts[len(place.parts)] = number(follow(frame, source).value + i)


class Program:
    def __init__(self, seed):
        self.rng, self.output, self.overlaps, self.apart = random.Random(seed), '', None, True
        rng, printed, helpers, body = self.rng, [], [], []
        e, f, given, mark = new_env(4), new_env(20), numbers([3, 5, 8]), number(9)
        state = Storage(parts={'out': new_out(30), 'env': Link(e), 'at': number(10), 'text': Link(given), 'num': number(11),
                               'inner': Storage(parts={'out': new_out(40), 'k': number(12)}), 'other': Link(rng.choice((e, f))), 'mark': Link(mark)})
        other = 'e' if state.parts['other'].to is e else 'f'
        nested, through = rng.random() < 0.4, rng.random() < 0.4
        ty, root = 'St', state
        if nested: ty, root = 'Nest', Storage(parts={'st': state, 'last': number(13), 'own': new_out(50), 'env': Link(f)})
        fields = [('s', *place) for place in places(ty, 's')]
        around = [] if through else [(name, *place) for name, kind in (('e', 'Env'), ('f', 'Env'), ('mark', 'u64')) for place in places(kind, name)]
        roots = {'s': root, 'e': e, 'f': f, 'mark': mark}
        careful = rng.random() < 0.65
        kept = []
        if not careful and rng.random() < 0.5:
            name, _, text, path, _, _ = rng.choice([place for place in fields + around if place[1] == 'u64' and len(place[3]) and not isinstance(place[3][-1], int)])
            body.append(f'let kept = ref {text}')
            kept.append(follow(roots[name], path))
            self.apart = False
        for number_of in range(rng.randint(1, 3)):
            chosen = self.fields_apart(fields) if careful else self.anything(fields + around)
            arguments, parameters, storages = [], [], []
            for mode, (name, kind, text, path, _, _) in chosen:
                storages.append((mode, follow(roots[name], path)))
                as_view = mode == 'ref' and kind in {'Buffer(u64)', '[]u64'} and (kind == '[]u64' or rng.random() < 0.5)
                parameters.append(('value', '[]u64') if as_view else (mode, kind))
                arguments.append(f'mut {text}' if mode == 'mut' else views(kind, text) if as_view else text)
            helper = Helper(rng, f'h{number_of}', parameters)
            helpers.append(helper.source)
            body.append(f'try {helper.name}({", ".join(arguments)})')
            for at, (mode, place) in enumerate(storages):
                if mode != 'mut': continue
                if any(overlap(place, held) for held in kept): self.overlaps = 'a ref that is read later'
                if any(overlap(place, held) for to, (how, held) in enumerate(storages) if to != at and how != 'value'): self.overlaps = 'another argument'
            if self.overlaps: break  # no output to compare: the program must be refused
            helper.run([Storage(place.value) if mode == 'value' else place for mode, place in storages], printed)
        if kept: body.append('print(kept + 0)')
        if kept and not self.overlaps: printed.append(str(kept[0].value))
        ends = [(name, text, path) for name, kind, text, path, _, _ in fields if kind == 'u64']
        if not self.overlaps: printed += [str(follow(roots[name], path).value) for name, _, path in ends]
        shows = ''.join(f'    print({text} + 0)\n' for _, text, _ in ends)
        made = f'''    let e = try new_env(4)
    let f = try new_env(20)
    let given = [3]u64 {{ 3, 5, 8 }}
    let mark: u64 = 9
    mut {"inside" if nested else "s"} = St {{ out: try new_out(30), env: ref e, at: 10, text: given[0..], num: 11, inner: In {{ out: try new_out(40), k: 12 }}, other: ref {other}, mark: ref mark }}
'''.replace('let e', 'mut e').replace('let f ', 'mut f ').replace('let mark', 'mut mark')
        if nested: made += '    mut s = Nest { st: move inside, last: 13, own: try new_out(50), env: ref f }\n'
        lines = ''.join(f'    {line}\n' for line in body)
        step = f'fn step(s: mut {ty}) -> mem.Error!void {{\n{lines}}}\n' if through else ''
        self.source = (HEAD + ''.join(helpers) + step + 'fn run() -> mem.Error!void {\n' + made
                       + ('    try step(mut s)\n' if through else lines) + shows + '}\nfn main() { run() catch print("failed") }\n')
        self.output = '\n'.join(printed) + '\n'

    def mode(self, place):
        _, kind, _, _, fixed, _ = place
        return 'mut' if not fixed and self.rng.random() < 0.55 else 'value' if kind == 'u64' and self.rng.random() < 0.5 else 'ref'

    def fields_apart(self, fields):
        """Two to four fields of the record; what is lent as mut has a path that diverges from all others."""
        found = []
        for place in self.rng.sample(fields[1:], 24):
            mode = self.mode(place)
            if all('mut' not in (mode, how) or any(a != b for a, b in zip(place[5], held[5])) for how, held in found): found.append((mode, place))
            if len(found) == 4: break
        return found[:self.rng.randint(2, 4)]

    def anything(self, every):
        self.apart = False
        near = self.rng.choice(every)
        return [(self.mode(place), place) for place in [near, *self.rng.sample(every, self.rng.randint(1, 2))]]


def examine(seed, backends=tuple(BACKENDS)):
    """(what happened, the finding or None) for one seed."""
    program = Program(seed)
    with tempfile.TemporaryDirectory() as work:
        code, message, typed = check(program.source, work)
        if typed is None:
            if code not in REFUSED: return 'refused', f'unexpected refusal: {code} {message}'
            return 'refused ' + code, f'a call whose arguments are fields apart is refused: {code} {message}' if program.apart else None
        if program.overlaps: return 'accepted', f'storage is lent as mut beside {program.overlaps}: accepted'
        for backend in backends:
            found = attempt(backend, typed, work)
            if found != program.output: return 'accepted', f'{backend} prints {found!r}, the model {program.output!r}'
    return 'accepted, fields apart' if program.apart else 'accepted, any places', None


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--seeds', default='0:200', help='START:STOP')
    parser.add_argument('--seed', type=int, help='print one program, what the model prints and the finding')
    parser.add_argument('--jobs', type=int, default=1)
    given = parser.parse_args()
    if given.seed is not None:
        program = Program(given.seed)
        print(program.source, '\nmodel:', program.overlaps or repr(program.output), examine(given.seed))
        return 0
    seeds = range(*map(int, given.seeds.split(':')))
    counts, findings = collections.Counter(), 0
    with ProcessPoolExecutor(given.jobs) as pool:
        for seed, (what, finding) in zip(seeds, pool.map(examine, seeds, chunksize=4)):
            counts[what] += 1
            if finding:
                findings += 1
                print(f'seed {seed}: {finding[:600]}', flush=True)
    print(dict(sorted(counts.items())), 'findings', findings)
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
