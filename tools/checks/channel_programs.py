#!/usr/bin/env python3
"""Random programs about the channels of core:sync and about cancellation, compared with a Python model.

    python3 tools/checks/channel_programs.py --seeds 0:60
    python3 tools/checks/channel_programs.py --seeds 0:20 --threads
    python3 tools/checks/channel_programs.py --seed 7 --show

One kind of function claims, uses, closes and drops the ends of a channel in a random order;
the model is a queue with a capacity and the state of each end. Another lets several
producers and consumers use one channel at once: what each task gets depends on the schedule,
but not the sum, the count, the order in which the messages of one producer arrive, or whether
a message is whole. The last kind has scopes whose tasks fail, are cancelled or meet a
deadline. --threads runs the native program on threads, also under the thread sanitizer.
"""
import argparse
from pathlib import Path
import random
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import number_programs  # noqa: E402

PRELUDE = '''import "core:sync"
import "base:mem"
error Error { include sync.BlockError, include task.Error, Bad { at: i32 } = "bad" }
type Tally { count: i32, sum: i64, torn: i32, late: i32, last: [4]i32 }
fn note(t: mut Tally, k: i32, whole: bool) {
    let from = (k / 1000) as usize
    t.count += 1
    t.sum += k as i64
    if !whole { t.torn += 1 }
    if t.last[from] >= k { t.late += 1 }
    t.last[from] = k
}
fn work(k: i32, cancel: task.Cancel) -> Error!i32 {
    try task.check(cancel)
    mut n = k
    for _i in 0..k % 50 { n = (n * 31 + 7) % 1000 }
    try task.check(cancel)
    if k % 4 == 0 { fail Error.Bad { at: n } }
    return n
}
fn state(cancel: task.Cancel) {
    task.check(cancel) catch |e| {
        print("state", error_name(e))
        return
    }
    print("state running")
}
fn told(result: Error!i32) {
    let n = result catch |e| {
        print("task", e)
        return
    }
    print("task", n)
}
'''
# type -> (written from the text of a number, what is printed of it); every number is below 4000.
KINDS = {'bool': ('{k} % 2 == 1', lambda k: str(k % 2 == 1).lower()), **{ty: (spread.write('{k}'), spread.held) for ty, spread in number_programs.SPREAD.items()}}
# The types from which a consumer gets the number back.
BACK = {ty: spread.read('{x}') for ty, spread in number_programs.SPREAD.items() if number_programs.WIDTH[ty] > 16}


class Channel:
    """The names and the texts of one form of channel."""
    def __init__(self, rng, name, parallel=False):
        self.name, self.family, self.message = name, rng.choice(('', 'multi', 'shared')), rng.choice(('', 'record', 'block'))
        if parallel and rng.random() < .7: self.family = 'shared'
        self.width = rng.randint(1, 4)
        count = 4 if self.message == 'record' else 1
        self.kinds = [rng.choice(list(BACK)) if parallel and i == 0 else rng.choice(list(KINDS)) for i in range(count)]
        self.senders = 1 if not self.family else rng.randint(1, 4)
        self.receivers = rng.randint(1, 4) if self.family == 'shared' else 1
        family, message = self.family, self.message
        types = ', '.join(self.kinds)

        def joined(*parts): return '_'.join(p for p in parts if p)

        def record(*parts): return ''.join(p.capitalize() for p in parts if p)
        self.make = joined(family, message, 'channel') if family or message else 'channel_of'
        self.type = f'sync.{record(family, message) or "Typed"}Channel({types})'
        sender, receiver = 'multi' if family == 'shared' else family, family
        self.tx = f'sync.{record(sender, message) or "Typed"}Sender({types})'
        self.rx = f'sync.{record(receiver, message) or "Typed"}Receiver({types})'
        self.claim_tx, self.claim_rx = f'sync.{joined(family, message, "sender")}', f'sync.{joined(family, message, "receiver")}'
        self.send, self.receive = f'sync.{joined("send", sender, message)}', f'sync.{joined("receive", receiver, message)}'
        self.close_tx, self.close_rx = f'sync.{joined("close", sender, message, "sender")}', f'sync.{joined("close", receiver, message, "receiver")}'
        self.record = f'sync.Record({types})'

    def create(self, capacity, senders=None, receivers=None):
        counts = [*([self.senders if senders is None else senders] if self.family else []), *([self.receivers if receivers is None else receivers] if self.family == 'shared' else [])]
        parts = [*self.kinds, *([self.width] if self.message == 'block' else []), capacity, *counts, 'mut heap']
        return f'sync.{self.make}({", ".join(map(str, parts))})'

    def index_tx(self, i): return f', {i}' if self.family else ''

    def index_rx(self, i): return f', {i}' if self.family == 'shared' else ''

    # A message holds the numbers k, k + 1, ... one for each field or cell.
    def value(self, k):
        texts = [KINDS[ty][0].format(k=f'({k} + {i})') for i, ty in enumerate(self.kinds)]
        if self.message == 'record': return f'{self.record} {{ first: {texts[0]}, second: {texts[1]}, third: {texts[2]}, fourth: {texts[3]} }}'
        if self.message == 'block':
            return f'[{self.width}]{self.kinds[0]} {{ {", ".join(KINDS[self.kinds[0]][0].format(k=f"({k} + {i})") for i in range(self.width))} }}'
        return texts[0]

    def places(self, x):
        return [f'{x}.{f}' for f in ('first', 'second', 'third', 'fourth')] if self.message == 'record' else [f'{x}[{i}]' for i in range(self.width)] if self.message == 'block' else [x]

    def printed(self, k):
        kinds = self.kinds * self.width if self.message == 'block' else self.kinds
        return ' '.join(str(KINDS[ty][1](k + i)) for i, ty in enumerate(kinds))

    def put(self, tx, k): return f'{self.send}({tx}, view(m))' if self.message == 'block' else f'{self.send}({tx}, {self.value(k)})'

    def got(self, rx, handler):
        """The statements that receive a message m."""
        if self.message == 'block': return [f'mut m = [{self.width}]{self.kinds[0]} {{ repeat {"false" if self.kinds[0] == "bool" else 0} }}', f'{self.receive}({rx}, mut m) {handler[0]}', *handler[1:]]
        return [f'let m = {self.receive}({rx}) {handler[0]}', *handler[1:]]

    def helpers(self):
        n, failed = self.name, lambda what: ['catch |e| {', f'    print("{what}", error_name(e))', '    return', '}']
        block = [f'let m = {self.value("k")}'] if self.message == 'block' else []
        put = [*block, f'{self.put("tx", "k")} catch |e| {{', *failed('put')[1:], 'print("put")']
        parts = [('put', f'tx: ref {self.tx}, k: i32', put), ('get', f'rx: ref {self.rx}', [*self.got('rx', failed('get')), f'print("get", {", ".join(self.places("m"))})'])]
        for name, what, close, end in (('shut_tx', 'tx', self.close_tx, self.tx), ('shut_rx', 'rx', self.close_rx, self.rx)):
            parts.append((name, f'{what}: ref {end}', [f'{close}({what}) catch |e| {{', *failed('close')[1:], 'print("close")']))
            parts.append((f'gone_{what}', f'{what}: {end}', ['print("gone")']))
        for what, claim, index in (('tx', self.claim_tx, self.index_tx('i')), ('rx', self.claim_rx, self.index_rx('i'))):
            # An end that is granted here is dropped, and so closed, at once.
            parts.append((f'try_{what}', f'ch: ref {self.type}, i: usize', [f'let end = {claim}(ch{index}) catch |e| {{', *failed('claim')[1:], f'gone_{what}{n}(move end)']))
        if self.message == 'block':
            other = self.width + 1
            parts.append(('wrong', f'tx: ref {self.tx}, rx: ref {self.rx}', [
                f'mut m = [{other}]{self.kinds[0]} {{ repeat {"false" if self.kinds[0] == "bool" else 0} }}',
                f'{self.send}(tx, view(m)) catch |e| {{ print(error_name(e)) }}',
                f'{self.receive}(rx, mut m) catch |e| {{ print(error_name(e)) }}']))
        return '\n'.join('\n'.join([f'fn {name}{n}({args}) {{', *indented(body), '}']) for name, args, body in sorted(parts, key=lambda p: not p[0].startswith('gone')))


class Ends:
    """The channel in one thread: 'new', 'live' or 'closed' for each end."""
    def __init__(self, ch, capacity, out): self.ch, self.capacity, self.out, self.queue, self.tx, self.rx = ch, capacity, out, [], ['new'] * ch.senders, ['new'] * ch.receivers

    def say(self, *words): self.out.append(' '.join(map(str, words)))

    def put(self, i, k):
        if self.tx[i] == 'closed' or all(s == 'closed' for s in self.rx): return self.say('put', 'Closed')
        if len(self.queue) == self.capacity: return self.say('put', 'Full')
        self.queue.append(k)
        self.say('put')

    def get(self, i):
        if self.rx[i] == 'closed': return self.say('get', 'Closed')
        if not self.queue: return self.say('get', 'Closed' if all(s == 'closed' for s in self.tx) else 'Empty')
        self.say('get', self.ch.printed(self.queue.pop(0)))

    def shut(self, ends, i):
        self.say('close', *(['Closed'] if ends[i] == 'closed' else []))
        ends[i] = 'closed'


def named(ch, out):
    """The full names of errors in what the model says."""
    enum = 'BlockError' if ch.message == 'block' else 'Error'
    names = {'Closed', 'Full', 'Empty', 'AlreadyTaken', 'InvalidCapacity'}
    return [' '.join(f'{enum if not line.startswith(("claim", "close")) else "Error"}.{w}' if w in names else w for w in line.split(' ')) for line in out]


def sequence(rng, index):
    """A function that uses the ends in a random order."""
    ch, out, lines = Channel(rng, f'_{index}'), [], []
    capacity = rng.randint(1, 4)
    ends, held = Ends(ch, capacity, out), set()  # the ends that a name holds
    lines += ['mut heap = system_allocator()', f'let ch = {ch.create(capacity)} catch |e| {{', '    print(error_name(e))', '    return', '}']
    gone = set()
    for _ in range(rng.randint(15, 45)):
        side = rng.choice(('tx', 'rx'))
        states, claim, at = (ends.tx, ch.claim_tx, ch.index_tx) if side == 'tx' else (ends.rx, ch.claim_rx, ch.index_rx)
        i = rng.randrange(len(states))
        name, roll = f'{side}{i}', rng.random()
        if roll < .06:
            far = i if rng.random() < .7 or not at(0) else rng.choice((len(states), 8, 900))
            lines.append(f'try_{side}{ch.name}(ch, {far})')
            if far >= len(states): out.append('claim InvalidCapacity')
            elif states[i] != 'new': out.append('claim AlreadyTaken')
            else:
                out.append('gone')
                states[i] = 'closed'
        elif states[i] == 'new':
            lines += [f'let {name} = {claim}(ch{at(i)}) catch |e| {{', '    print(error_name(e))', '    return', '}']
            states[i] = 'live'
            held.add(name)
        elif name not in held: continue
        elif roll < .11:
            lines.append(f'shut_{side}{ch.name}({name})')
            ends.shut(states, i)
        elif roll < .14:
            lines.append(f'gone_{side}{ch.name}(move {name})')
            held.discard(name)
            out.append('gone')
            states[i] = 'closed'
        elif roll < .2 and ch.message == 'block' and {'tx0', 'rx0'} <= held:
            lines.append(f'wrong{ch.name}(tx0, rx0)')
            out += ['BlockError.WrongWidth'] * 2
        elif side == 'tx':
            k = rng.randrange(3990)
            lines.append(f'put{ch.name}({name}, {k})')
            ends.put(i, k)
        else:
            lines.append(f'get{ch.name}({name})')
            ends.get(i)
    # An unused end stays open to the end of the function.
    lines += [f'gone_{n[:2]}{ch.name}(move {n})' for n in sorted(held)]
    out += ['gone'] * len(held)
    return '\n'.join([ch.helpers(), f'fn seq{ch.name}() {{', *indented(lines), '}']), f'seq{ch.name}()', named(ch, out)


def crowd(rng, index, scale):
    """Producers and consumers that use one channel at once."""
    ch = Channel(rng, f'_{index}', parallel=True)
    each, producers, consumers = rng.choice((3, 8, 20)) * scale, ch.senders, ch.receivers
    given = rng.random() < .3  # the producers own their ends and drop them, and there is room for every message
    capacity = each * producers if given else rng.choice((1, 2, 3, 17, 64))
    n = ch.name
    places = ch.places('m')
    kinds = ch.kinds * ch.width if ch.message == 'block' else ch.kinds
    whole = ' and '.join(f'{p} == ({KINDS[ty][0].format(k=f"(k + {i})")})' for i, (p, ty) in enumerate(zip(places, kinds))) or 'true'
    block = [f'    let m = {ch.value("(from * 1000 + i)")}'] if ch.message == 'block' else []
    again = '            if why == sync.BlockError.Busy { continue }' if ch.message == 'block' else '            if why == sync.Error.Busy { continue }'
    parts = ['\n'.join([  # a task never waits for another, except for the moment in which one holds the gate
        f'fn offer{n}(tx: {"" if given else "ref "}{ch.tx}, from: i32, start: i32) -> i32 {{', '    mut i = start', f'    while i < {each} {{',
        *indented(block), f'        {ch.put("tx", "(from * 1000 + i)")} catch |why| {{', *([again] if given else []), '            return i', '        }', '        i += 1', '    }', '    return i', '}']),
        '\n'.join([f'fn take{n}(rx: ref {ch.rx}, t: mut Tally) -> bool {{', '    while true {', *indented(indented(ch.got('rx', [
            'catch |why| {', f'    return why == sync.{"BlockError" if ch.message == "block" else "Error"}.Closed', '}']))),
            f'        let k = {BACK[ch.kinds[0]].format(x=places[0])}', f'        note(mut t, k, {whole})', '    }', '    return false', '}'])]
    fail = 'BlockError' if ch.message == 'block' else 'Error'
    lines = ['mut heap = system_allocator()', f'let ch = try {ch.create(capacity)}',
             *(f'let tx{i} = try {ch.claim_tx}(ch{ch.index_tx(i)})' for i in range(producers)), *(f'let rx{i} = try {ch.claim_rx}(ch{ch.index_rx(i)})' for i in range(consumers)),
             *(f'mut t{i} = Tally {{ count: 0, sum: 0, torn: 0, late: 0, last: [4]i32 {{ repeat -1 }} }}' for i in range(consumers)), *(f'mut n{i} = 0' for i in range(producers))]
    spawns = [*((f'p{i}', f'offer{n}({"move " if given else ""}tx{i}, {i}, n{i})', f'n{i} = try task.join(move p{i})') for i in range(producers)),
              *((f'c{i}', f'take{n}(rx{i}, mut t{i})', f'let _d{i} = try task.join(move c{i})') for i in range(consumers))]
    rng.shuffle(spawns)
    scope = [f'try task_scope s = task.scope(executor, task.Policy.{rng.choice(("join_all", "fail_fast"))}) {{', *(f'    let {name} = try spawn s, {call}' for name, call, _ in spawns)]
    rng.shuffle(spawns)
    scope += [*(f'    {join}' for *_, join in spawns), '}']
    if given: lines += scope
    else:
        # The caller goes on alone after each round, so every round makes progress.
        lines += [f'while {" or ".join(f"n{i} < {each}" for i in range(producers))} {{', *indented(scope),
                  *(f'    n{i} = offer{n}(tx{i}, {i}, n{i})' for i in range(producers)), *(f'    let _e{i} = take{n}(rx{i}, mut t{i})' for i in range(consumers)), '}']
        lines += [f'try {ch.close_tx}(tx{i})' for i in range(producers)]
    lines += [f'print(take{n}(rx{i}, mut t{i}))' for i in range(consumers)]
    total = [' + '.join(f't{i}.{f}' for i in range(consumers)) for f in ('count', 'sum', 'torn', 'late')]
    lines.append(f'print({", ".join(total)})')
    parts.append('\n'.join([f'fn crowd{n}(executor: task.Executor) -> Error!void {{', *indented(lines), '}']))
    numbers = [i * 1000 + j for i in range(producers) for j in range(each)]
    out = ['true'] * consumers + [f'{len(numbers)} {sum(numbers)} 0 0']
    return '\n'.join(parts), f'crowd{n}(executor) catch |e| {{ print("scope", e) }}', out


class Scopes:
    """Scopes whose tasks fail or do not start. `flag` is what a token of the scope reads."""
    def __init__(self, rng, index):
        self.rng, self.name, self.count, self.out = rng, f'scopes_{index}', 0, []
        lines = []
        for _ in range(rng.randint(2, 3)):
            text, error = self.scope(1)
            lines += text
            if error:
                break
        else:
            lines.append('print("end")')
            self.out.append('end')
        if error: self.out.append(f'scope {error}')
        self.text = '\n'.join([f'fn {self.name}(executor: task.Executor) -> Error!void {{', *indented(lines), '}'])

    def fresh(self, prefix):
        self.count += 1
        return f'{prefix}{self.count}'

    def outcome(self, k, flag):
        """What work(k, a token that reads flag) gives."""
        if flag: return f'Error.{flag}'
        n = k
        for _ in range(k % 50): n = (n * 31 + 7) % 1000
        return f'Error.Bad(Bad {{at: {n}}})' if k % 4 == 0 else n

    def scope(self, depth):
        """(lines, the error with which it ends)."""
        r, s, cancel = self.rng, self.fresh('s'), self.fresh('t')
        fast, flag, waiting, error, before = r.random() < .6, None, [], None, len(self.out)
        lines = []
        if r.random() < .3:
            span = r.choice((0, -5, 1000))
            lines.append(f'time.cancel_after({s}, time.test_clock(), time.from_nanos({span}))')
            if span <= 0: flag = 'DeadlineExceeded'
        lines.append(f'let {cancel} = task.cancel_token({s})')
        for _ in range(r.randint(2, 7)):
            roll = r.random()
            if roll < .2:
                lines.append(f'state({cancel})')
                # A token reads a failure only once it was joined; what a running task did is not known.
                if any(failed for _, _, failed in waiting) and fast: lines.pop()
                else: self.out.append(f'state Error.{flag}' if flag else 'state running')
            elif roll < .7:
                # Under fail_fast a failure ends the round: it is joined before the next spawn.
                k, own = r.randrange(1000), r.random() < .8
                name = self.fresh('h')
                got = f'Error.{flag}' if flag and (fast or flag == 'DeadlineExceeded') else self.outcome(k, flag if own else None)
                lines.append(f'let {name} = try spawn {s}, work({k}, {cancel if own else "task.never_cancelled()"})')
                failed = isinstance(got, str)
                waiting.append((name, got, failed))
                if failed and fast: flag = self.join(lines, waiting, flag, fast)
            elif roll < .85 and waiting: flag = self.join(lines, waiting, flag, fast)
            elif depth and not (fast and any(f for *_, f in waiting)):
                text, inner = self.scope(depth - 1)
                lines += text
                if inner:
                    error = inner
                    break
        if error is None and waiting:
            if r.random() < .6: self.join(lines, waiting, flag, fast)
            else: error = next((got for _, got, failed in waiting if failed), None)
        return [f'try task_scope {s} = task.scope(executor, task.Policy.{"fail_fast" if fast else "join_all"}) {{', *indented(lines), '}'], error

    def join(self, lines, waiting, flag, fast):
        self.rng.shuffle(waiting)
        for name, got, failed in waiting:
            lines.append(f'told(task.join(move {name}))')
            self.out.append(f'task {got}')
            if failed and fast and flag is None: flag = 'Cancelled'
        waiting.clear()
        return flag


def generate(seed, executor='task.sequential()'):
    """(source, output)."""
    rng = random.Random(f'channels:{seed}')
    parts, main, output = [PRELUDE], [], []
    for index in range(12):
        if index % 3 == 2:
            scopes = Scopes(rng, index)
            text, call, out = scopes.text, f'{scopes.name}(executor) catch |e| {{ print("scope", e) }}', scopes.out
        else: text, call, out = sequence(rng, index) if index % 3 == 0 else crowd(rng, index, 20 if 'host' in executor else 1)
        parts.append(text)
        main += [f'print("part {index}")', call]
        output += [f'part {index}', *out]
    head = ['fn main(host: Host) {', f'    let executor = {executor}'] if 'host' in executor else ['fn main() {', f'    let executor = {executor}']
    return '\n'.join([*parts, *head, *indented([*main, 'print(live_allocations())']), '}', '']), ''.join(line + '\n' for line in [*output, '0'])


def indented(lines): return ['    ' + line for line in lines]


def threads(seed, folder, sanitizers=('thread', 'address,undefined')):
    """The problems of the program of a seed on a pool of threads."""
    from tools.checks.task_exits import threaded
    source, output = generate(seed, 'task.parallel(host)')
    path, found = Path(folder) / 'main.crk', []
    path.write_text(source, encoding='utf-8')
    for name, code, printed, report in threaded(path, Path(folder) / 'threaded', sanitizers):
        if code is None: found.append(f'{name}: not available: {report[:200]}')
        elif code or printed.decode() != output:
            at = next((f'line {i}: {a!r}, the model says {b!r}' for i, (a, b) in enumerate(zip(printed.decode().splitlines() + ['(end)'], output.splitlines() + ['(end)'])) if a != b), '')
            found.append(f'{name}: exit {code}; {at} {report[:1500].decode(errors="replace")}')
    return found


def main(argv=None):
    if '--threads' not in (argv if argv is not None else sys.argv): return number_programs.whole_programs(generate, __doc__, argv)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--threads', action='store_true', required=True)
    parser.add_argument('--seeds', default='0:10')
    args = parser.parse_args(argv)
    seeds, failed = range(*map(int, args.seeds.split(':'))), 0
    for seed in seeds:
        with tempfile.TemporaryDirectory() as folder: found = threads(seed, folder)
        failed += bool(found)
        for line in found: print(f'seed {seed}: {line}', flush=True)
    print(f'{len(seeds)} programs on threads, {failed} with a problem')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
