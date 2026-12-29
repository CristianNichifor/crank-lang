"""Check both sides of one source edit against independent language expectations.

    python3 tools/checks/feature_programs.py --family reassigned-views --seed 0
    python3 tools/checks/feature_programs.py --family trait-collisions --seed 1 --variant invalid
    python3 tools/checks/feature_programs.py --family unread-errors --seeds 0:3
    python3 tools/checks/feature_programs.py --family borrowed-match-exits --seed 0 --variant invalid
    python3 tools/checks/feature_programs.py --family borrowed-map-pairs --seed 1 --variant invalid

Single-seed replay writes the program to stdout and any mismatch to stderr.
"""
import argparse
from dataclasses import dataclass
from pathlib import Path
import random
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.checks import ownership_programs as programs  # noqa: E402


@dataclass(frozen=True)
class CrossFeatureCase:
    source: str
    output: str
    invalid: str
    diagnostic: str


def reassigned_views(seed):
    rng = random.Random(seed)
    first, fill, selected, total, amount, count, tail, guard = rng.sample(range(1, 100), 8)
    offset = rng.randrange(3)
    paths = rng.sample(range(3), 3)
    # Keep both forms in the existing two-seed CI budget. The generic
    # record carries a different lender into the same disjoint field call
    # on the early return than on the propagated error and normal exit.
    alternate = amount
    state_type = 'type State { total: i32, input: ref Input, count: i32 }'
    setup = f'mut state = State {{ total: {total}, input: ref input, count: {count} }}'
    if seed % 2:
        alternate = rng.randrange(100, 200)
        state_type = """type State(comptime T: Type) { total: i32, input: ref T, count: i32 }

fn choose(comptime T: Type, a: ref T, b: ref T, path: i32, total: i32, count: i32) -> State(T) {
    if path == 0 { return State(T) { total, input: ref a, count } }
    return State(T) { total, input: ref b, count }
}"""
        setup = f"""let other = Input {{ amount: {alternate} }}
    mut state = choose(input, other, path, {total}, {count})"""
    loan = '        lend(mut state.total, state.input, mut state.count, fn [copy rest]() { return rest[0] })'
    program = f'''import "base:cleanup"
import "base:mem"

error Error {{ include mem.Error, Stop }}

type Guard {{ id: i32 }}
impl cleanup.Cleanup for Guard {{
    fn cleanup(self: mut Self) {{ print("drop", self.id) }}
}}

type Input {{ amount: i32 }}
{state_type}

fn note(guard: ref Guard) {{ print("defer", guard.id) }}

fn lend(total: mut i32, input: ref Input, count: mut i32, read: ref fn() -> i32) {{
    count += input.amount
    total += read() + count
    print("lend", total, count)
}}

fn step(path: i32) -> Error!i32 {{
    if path == 1 {{ fail Error.Stop }}
    return {tail}
}}

fn run(path: i32) -> Error!i32 {{
    let outer = Guard {{ id: {guard} }}
    defer note(ref outer)
    mut heap = system_allocator()
    mut before = try buffer.fill(mut heap, 3, {first})
    mut after = try buffer.fill(mut heap, 3, {fill})
    after[{offset}] = {selected}
    let input = Input {{ amount: {amount} }}
    {setup}
    mut rest = before[0..]
    print("first", rest[0])
    if path >= 0 {{
        let first = Guard {{ id: {guard + 1} }}
        let second = Guard {{ id: {guard + 2} }}
        defer note(ref first)
        defer note(ref second)
        rest = after[{offset}..]
{loan}
        before[{offset}] = {tail}
        if path == 0 {{ return state.total }}
        let end = try step(path)
        print("tail", end)
    }}
    return state.count
}}

fn main() {{
    let paths = [3]i32 {{{', '.join(map(str, paths))}}}
    for path in paths {{
        print("run", path)
        print("result", run(path) catch -1)
        print("live", live_allocations())
    }}
}}
'''
    # Predict the chosen input and the resulting field updates for each exit.
    # The returned value (or handled error) is observed after both scope exits.
    events = []
    for path in paths:
        updated = count + (amount if path == 0 else alternate)
        result = total + selected + updated
        events.extend((f'run {path}', f'first {first}', f'lend {result} {updated}'))
        if path == 2:
            events.append(f'tail {tail}')
        events.extend((f'defer {guard + 2}', f'defer {guard + 1}', f'drop {guard + 2}', f'drop {guard + 1}',
                       f'defer {guard}', f'drop {guard}', f'result {(result, -1, updated)[path]}', 'live 0'))
    if seed % 2:
        invalid = program.replace(loan, f'        after[{offset}] = {tail}\n{loan}', 1)
        diagnostic = 'E172'
    else:
        invalid = program.replace('mut state.count, fn', 'mut state.total, fn', 1)
        diagnostic = 'E112'
    return CrossFeatureCase(program, '\n'.join(events) + '\n', invalid, diagnostic)


def trait_collisions(seed):
    left, right, tail, offset, marker = random.Random(seed).sample(range(1, 50), 5)
    program = f'''import "base:equal" as eq
import "base:iter"

trait Equal {{ fn equal(self: ref Self, other: ref Self) -> bool }}
trait Iterable {{ fn start(self: ref Self) -> i32 }}
trait MutableIterable {{ fn start(self: ref Self) -> i32 }}

type Ring {{ data: [3]i32 }}
type Spare {{ data: [3]i32 }}

impl Equal for Ring {{
    fn equal(self: ref Ring, other: ref Ring) -> bool {{ return self.data[0] == other.data[0] }}
}}
impl Iterable for Ring {{
    fn start(self: ref Ring) -> i32 {{ return {marker} }}
}}
impl MutableIterable for Ring {{
    fn start(self: ref Ring) -> i32 {{ return {marker + 50} }}
}}

impl eq.Equal for Ring {{
    fn equal(self: ref Self, other: ref Self) -> bool {{ return self.data[1] == other.data[1] }}
}}
impl iter.Iterable for Ring {{
    fn start(self: ref Self) -> u64 {{ return 0 }}
    fn has_item(self: ref Self, cursor: u64) -> bool {{ return cursor < 3 }}
    fn item(self: ref Self, cursor: u64) -> i32 {{ return self.data[cursor] }}
    fn advance(self: ref Self, cursor: u64) -> u64 {{ return cursor + 1 }}
}}
impl iter.MutableIterable for Ring {{
    fn start(self: ref Self) -> u64 {{ return 0 }}
    fn has_item(self: ref Self, cursor: u64) -> bool {{ return cursor < 3 }}
    fn item(self: mut Self, cursor: u64) -> mut i32 {{ return mut self.data[cursor] }}
    fn advance(self: ref Self, cursor: u64) -> u64 {{ return cursor + 1 }}
}}

fn main() {{
    mut a = Ring {{ data: [3]i32 {{{left}, {right}, {tail}}} }}
    let b = Ring {{ data: [3]i32 {{{left}, {right + 1}, {tail}}} }}
    let c = Ring {{ data: [3]i32 {{{left + 1}, {right}, {tail}}} }}
    print("equal", a == b, Equal.equal(a, b), a == c, Equal.equal(a, c))
    mut sum = 0
    for x in a {{ sum += x }}
    print("read", sum, Iterable.start(a))
    for mut x in a {{ x += {offset} }}
    print("write", a.data[0], a.data[1], a.data[2], MutableIterable.start(a))
}}
'''
    # Equality compares the middle field, while the explicit trait compares the first.
    output = ('equal false true true false\n'
              f'read {left + right + tail} {marker}\n'
              f'write {left + offset} {right + offset} {tail + offset} {marker + 50}\n')
    trait = ('eq.Equal', 'iter.Iterable', 'iter.MutableIterable')[seed % 3]
    invalid = program.replace(f'impl {trait} for Ring', f'impl {trait} for Spare', 1)
    return CrossFeatureCase(program, output, invalid, 'E223')


def unread_errors(seed):
    threshold, gain, sentinel = random.Random(seed).sample(range(10, 100), 3)
    ignored = threshold - 4
    arguments = (threshold - 3, threshold - 1, threshold + 1)
    program = f'''error Decision {{ No }}

fn vote(n: i32) -> Decision!i32 {{
    print("vote", n)
    if n < {threshold} {{ fail Decision.No }}
    return n + {gain}
}}

fn invoke(read: ref fn() -> i32) -> i32 {{ return read() }}

fn evaluate(n: i32) -> i32 {{
    mut kept = vote(n)
    if n < {threshold} {{
        let kept = vote(n + 1)
        print("shadow", kept catch -{sentinel})
    }}
    kept = vote(n + 2)
    print("stored", kept catch -{sentinel})
    return invoke(fn [copy n]() {{
        let closed = vote(n)
        return closed catch -{sentinel}
    }})
}}

fn main() {{
    let _ = vote({ignored})
    let inputs = [3]i32 {{{', '.join(map(str, arguments))}}}
    for n in inputs {{ print("result", evaluate(n)) }}
}}
'''

    def result(n):
        return n + gain if n >= threshold else -sentinel

    events = [f'vote {ignored}']
    for n in arguments:
        events.append(f'vote {n}')
        if n < threshold:
            events.extend((f'vote {n + 1}', f'shadow {result(n + 1)}'))
        events.extend((f'vote {n + 2}', f'stored {result(n + 2)}', f'vote {n}', f'result {result(n)}'))
    # An assignment and a read of the other binding are insufficient uses.
    read = ('"stored", kept', '"shadow", kept', 'return closed')[seed % 3]
    invalid = program.replace(f'{read} catch -{sentinel}', f'{read.rsplit(" ", 1)[0]} -{sentinel}', 1)
    return CrossFeatureCase(program, '\n'.join(events) + '\n', invalid, 'E151')



def borrowed_match_exits(seed):
    rng = random.Random(seed)
    owner, data, count, amount, extra, guard = rng.sample(range(1, 100), 6)
    paths = rng.sample(range(3), 3)
    program = f'''import "base:cleanup"
import "base:mem"

error StepError {{ Stop {{ at: i32 }} }}
error RunError {{ include mem.Error, include StepError }}

type File {{ id: i32, data: Buffer(i32) }}
impl cleanup.Cleanup for File {{
    fn cleanup(self: mut Self) {{ print("close", self.id, self.data[0]) }}
}}
type Mark {{ id: i32 }}
impl cleanup.Cleanup for Mark {{ fn cleanup(self: mut Self) {{ print("drop", self.id) }} }}
enum Job {{ Open(File), Idle }}
enum Work {{ Ready(Job), Empty }}
type Stats {{ count: i32, amount: i32, extra: i32 }}

fn leave(mark: ref Mark, path: i32) {{ print("leave", path, mark.id) }}

fn invoke(count: mut i32, amount: i32, extra: mut i32, read: ref fn(i32) -> StepError!i32) -> StepError!i32 {{
    count += amount
    extra += 1
    print("lend", count, extra)
    return try read(count)
}}

fn run(path: i32) -> RunError!i32 {{
    mut heap = system_allocator()
    let work = Work.Ready(Job.Open(File {{ id: {owner}, data: try buffer.fill(mut heap, 2, {data}) }}))
    mut stats = Stats {{ count: {count}, amount: {amount}, extra: {extra} }}
    match borrow work {{
        Work.Ready(job) {{
            match borrow job {{
                Job.Open(file) {{
                    let mark = Mark {{ id: {guard} }}
                    defer leave(ref mark, path)
                    let answer = try invoke(mut stats.count, stats.amount, mut stats.extra, fn [ref file, copy path](n) -> StepError!i32 {{
                        let at = n + file.data[0]
                        print("read", at)
                        if path == 1 {{ fail StepError.Stop {{ at }} }}
                        return at
                    }})
                    if path == 0 {{ return answer }}
                    print("tail", stats.count, stats.extra)
                    return answer + stats.extra
                }}
                Job.Idle {{ return -2 }}
            }}
        }}
        Work.Empty {{ return -3 }}
    }}
}}

fn show(path: i32) {{
    let answer = run(path) catch |why| {{
        match why {{
            RunError.Stop {{ at }} {{ print("stop", at) }}
            _ {{ print("unexpected error") }}
        }}
        return
    }}
    print("result", answer)
}}

fn main() {{
    let paths = [3]i32 {{{', '.join(map(str, paths))}}}
    for path in paths {{
        print("run", path)
        show(path)
        print("live", live_allocations())
    }}
}}
'''
    # In each branch, the arm exits before the borrowed owner closes. The caller
    # only observes the result or the translated variant after that cleanup.
    count += amount
    extra += 1
    at = count + data
    events = []
    for path in paths:
        events.extend((f'run {path}', f'lend {count} {extra}', f'read {at}'))
        if path == 2:
            events.append(f'tail {count} {extra}')
        events.extend((f'leave {path} {guard}', f'drop {guard}', f'close {owner} {data}'))
        events.append(f'stop {at}' if path == 1 else f'result {at + (extra if path == 2 else 0)}')
        events.append('live 0')
    if seed % 2:
        invalid = program.replace('mut stats.extra, fn', 'mut stats.count, fn', 1)
        diagnostic = 'E112'
    else:
        invalid = program.replace('match borrow job', 'match move job', 1)
        diagnostic = 'E160'
    return CrossFeatureCase(program, '\n'.join(events) + '\n', invalid, diagnostic)


def borrowed_map_pairs(seed):
    """The local iterator dies at return. The returned key and value still borrow the map."""
    rng = random.Random(seed)
    first, last = rng.sample(range(1000, 2000), 2)
    a, b = rng.sample('abcdefghijklmnopqrstuvwxyz', 2)
    # Removing a different entry moves the borrowed one into its place.
    # Alternate which projection keeps the loan live at that point.
    if seed % 2:
        before = '    let saved = row.key\n    print("value", row.value[0])'
        final = '    print("key", saved[0] as i32)'
        events = [f'value {last}', f'key {ord(b)}']
        diagnostic = 'E172'  # the key slice alone keeps the loan live
    else:
        before = '    print("key", row.key[0] as i32)'
        final = '    print("value", row.value[0])'
        events = [f'key {ord(b)}', f'value {last}']
        diagnostic = 'E715'  # the pair itself is still live
    take = f'    let old = try map.take(mut table, "{a}")'
    program = f'''import "core:map"

fn pick(comptime T: Type, table: ref map.Map(T), key: []u8) -> map.Error!map.Pair(T) {{
    let rows = map.pairs(table)
    for row in rows {{
        if row.key == key {{ return row }}
    }}
    fail map.Error.KeyNotFound
}}

fn run() -> map.Error!void {{
    mut heap = system_allocator()
    mut table = try map.new(Buffer(i32), mut heap, 2)
    let left = try buffer.fill(mut heap, 1, {first})
    let right = try buffer.fill(mut heap, 1, {last})
    try map.add(mut table, "{a}", move left)
    try map.add(mut table, "{b}", move right)
    let row = try pick(table, "{b}")
{before}
{final}
{take}
    print("taken", old[0])
    let again = try pick(table, "{b}")
    print("remaining", again.key[0] as i32, again.value[0])
}}

fn main() {{
    run() catch {{ print("unexpected error") }}
    print("live", live_allocations())
}}
'''
    invalid = program.replace(f'{final}\n{take}', f'{take}\n{final}')
    events.extend((f'taken {first}', f'remaining {ord(b)} {last}', 'live 0'))
    return CrossFeatureCase(program, '\n'.join(events) + '\n', invalid, diagnostic)


FAMILIES = {'reassigned-views': reassigned_views, 'trait-collisions': trait_collisions,
            'unread-errors': unread_errors, 'borrowed-match-exits': borrowed_match_exits,
            'borrowed-map-pairs': borrowed_map_pairs}
CROSS_FEATURE_SEEDS = {'reassigned-views': range(2), 'trait-collisions': range(3),
                       'unread-errors': range(3), 'borrowed-match-exits': range(1),
                       'borrowed-map-pairs': range(2)}


def compare(case, backends):
    with tempfile.TemporaryDirectory(prefix='feature-') as work:
        code, message, typed = programs.check(case.source, work)
        if code != 'ok':
            return f'valid program refused with {code}: {message}'
        for backend in backends:
            output = programs.attempt(backend, typed, work)
            if output != case.output:
                return f'{backend}: {programs.difference(output, case.output)}'
        code, message, _ = programs.check(case.invalid, work)
        if code != case.diagnostic:
            return f'invalid program expected {case.diagnostic}, got {code}: {message}'


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--family', choices=FAMILIES, required=True)
    seeds = parser.add_mutually_exclusive_group(required=True)
    seeds.add_argument('--seed', type=int)
    seeds.add_argument('--seeds', help='START:STOP')
    parser.add_argument('--variant', choices=('valid', 'invalid'), help='source to print with --seed')
    args = parser.parse_args()
    generate = FAMILIES[args.family]
    if args.seed is not None:
        case = generate(args.seed)
        problem = compare(case, programs.BACKENDS)
        invalid = args.variant == 'invalid' or (not args.variant and problem and problem.startswith('invalid program'))
        print(case.invalid if invalid else case.source, end='')
        if problem:
            print(problem, file=sys.stderr)
        return int(bool(problem))
    if args.variant:
        parser.error('--variant requires --seed')
    try:
        start, stop = map(int, args.seeds.split(':'))
    except ValueError:
        parser.error('expected START:STOP')
    if stop <= start:
        parser.error('empty seed range')
    findings = 0
    for seed in range(start, stop):
        problem = compare(generate(seed), programs.BACKENDS)
        if problem:
            print(f'FINDING seed {seed}: {problem}', flush=True)
            findings += 1
    print(f"{dict(accepted=stop-start, refused=stop-start)} findings {findings}")
    return int(bool(findings))


if __name__ == '__main__':
    sys.exit(main())
