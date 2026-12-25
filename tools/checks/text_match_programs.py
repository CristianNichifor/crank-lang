#!/usr/bin/env python3
"""Random programs with match on text, compared with the same programs written as chains of if.

    python3 tools/checks/text_match_programs.py --seeds 0:60
    python3 tools/checks/text_match_programs.py --seed 7 --show

A match reads a str, a []u8, a view of an owner, of a field or of a borrowed result. Its arms read,
write, grow, replace or move what the text was read from, count, defer, match again, and leave with
return, fail, break or continue. The other form binds the value once and tests it with
if h == "a" or h == "b" { ... } else if ...

- Each function is checked alone in both forms: the compiler must accept both, or refuse both with one code.
- The accepted ones run together: the interpreter gives the output of the if form, and the match form must
  print the same on every backend, native with the address and undefined-behaviour sanitizers.

No statement stands after a match that always leaves: of such dead code both forms refuse some that the other accepts.
"""
import argparse
from pathlib import Path
import random
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import number_programs  # noqa: E402

FUNCTIONS = 14
PRELUDE = '''import "base:mem"
error Fail { Bad, include mem.Error }
type Rec { name: Buffer(u8), n: i32 }
fn copy(text: []u8) -> Fail!Buffer(u8) {
    mut heap = system_allocator()
    return try clone(mut heap, text)
}
fn sink(b: Buffer(u8)) -> i32 { return b.len as i32 }
fn sink_rec(r: Rec) -> i32 { return r.name.len as i32 + r.n }
fn name_of(r: ref Rec) -> []u8 { return view(r.name) }
fn add(text: []u8) -> i32 {
    mut sum: i32 = 0
    for byte in text { sum = int.wrapping_add(int.wrapping_mul(sum, 31), byte as i32) }
    return sum & 65535
}
fn say(n: i32) { print("end", n) }
'''
# parameter, the matched value, the place that owns the text (None: nothing to change), how to pass a text
KINDS = {
    'str': ('s: str', ('s',), None),
    'slice': ('s: []u8', ('s', 's[0..s.len]'), None),
    'own': ('b: Buffer(u8)', ('view(b)', 'b[0..b.len]'), 'b'),
    'mut': ('b: mut Buffer(u8)', ('view(b)',), 'b'),
    'named': ('b: mut Buffer(u8)', ('v',), 'b'),
    'rec': ('r: Rec', ('view(r.name)', 'name_of(ref r)'), 'r.name'),
    'recmut': ('r: mut Rec', ('view(r.name)', 'name_of(ref r)'), 'r.name'),
}


class Function:
    def __init__(self, rng, name):
        self.rng, self.name, self.kind, self.hidden = rng, name, rng.choice(list(KINDS)), 0
        self.parameter, self.values, self.place = KINDS[self.kind]
        self.words = self.pool()
        self.moves = rng.random() < .5
        body = []
        if self.kind in {'own', 'rec'} and rng.random() < .7:
            old = 'b' if self.kind == 'own' else 'r'
            self.parameter = self.parameter.replace(old + ':', 'given:', 1)
            body.append(f'mut {old} = move given')
            self.changes = True
        else: self.changes = self.kind in {'mut', 'named', 'recmut'}
        if self.kind == 'named': body.append('let v = view(b)')
        body.append('mut total: i32 = 0')
        self.loop = rng.random() < .4
        if self.loop:
            body += ['for turn in 0..3 {', [f'total += {rng.randrange(9)}', *self.block(2, True)], '}']
        else: body += self.block(2, False)
        self.body = body if leaves(body) else [*body, 'return total']

    def pool(self):
        rng, count = self.rng, self.rng.choice((2, 3, 5, 8, 12, 20))
        letters = rng.choice(('ab', 'abcd', 'xyé', 'a\n"\\'))
        found = {''.join(rng.choice(letters) for _ in range(rng.choice((0, 1, 1, 2, 3, 3, 3, 4, 9, 17)))) for _ in range(count * 3)}
        return sorted(found)[:count] or ['a']

    def block(self, depth, loop):
        """Statements; a match is ('match', value, arms, wildcard)."""
        out = []
        for _ in range(self.rng.randint(0, 2)): out += self.plain(loop, False)
        if depth: out.append(self.match(depth, loop))
        if leaves(out): return out
        for _ in range(self.rng.randint(0, 2)): out += self.plain(loop, False)
        return out

    def match(self, depth, loop):
        rng = self.rng
        words = rng.sample(self.words, rng.randint(1, len(self.words)))
        arms, returns = [], rng.random() < .3
        while words:
            take = 1 if rng.random() < .6 else rng.randint(1, min(4, len(words)))
            arms.append((words[:take], self.arm(depth, loop, returns)))
            words = words[take:]
        return ('match', rng.choice(self.values), arms, self.arm(depth, loop, False))

    def arm(self, depth, loop, returns):
        out = []
        for _ in range(self.rng.choice((0, 1, 1, 2, 3))):
            if not leaves(out): out += self.plain(loop, True)
        if depth > 1 and self.rng.random() < .15 and not leaves(out): out.append(self.match(depth - 1, loop))
        if returns and not leaves(out): out.append(f'return total + {self.rng.randrange(99)}')
        return out

    def plain(self, loop, leaves):
        rng, place = self.rng, self.place
        read = {'str': 'view(s)', 'slice': 's', 'named': rng.choice(('v', 'view(b)'))}.get(self.kind) or f'view({place})'
        ways = [[f'total += {rng.randrange(99)}'], [f'total += add({read})'], [f'defer say({rng.randrange(99)})']]
        if self.changes:
            ways += [[f'for i in 0..{place}.len {{ {place}[i] = {rng.choice(("97", "98", "120"))} }}'],
                     [f'{place} = try copy(view({chr(34)}{rng.choice(("a", "ab", "zz"))}{chr(34)}))'],
                     [f'try buffer.push(mut {place}, 98)']]
        if self.moves and place is not None and leaves:
            ways += [[f'total += sink(move {place})' if '.' not in place else 'total += sink_rec(move r)']] * 2
        if leaves:
            ways += [['return total'], ['fail Fail.Bad']]
            if loop: ways += [['break'], ['continue']]
        way = rng.choice(ways)
        return [f'if total % 2 == {rng.randrange(2)} {{', way, '}'] if rng.random() < .25 else way

    def text(self, form):
        self.hidden = 0
        lines = [f'fn {self.name}({self.parameter}) -> Fail!i32 {{', *self.render(self.body, form, 1), '}']
        return '\n'.join(lines)

    def render(self, body, form, depth):
        out, pad = [], '    ' * depth
        for item in body:
            if isinstance(item, str): out.append(pad + item)
            elif isinstance(item, list): out += self.render(item, form, depth + 1)
            elif form == 'match':
                _, value, arms, rest = item
                out.append(f'{pad}match {value} {{')
                for words, arm in [*arms, (None, rest)]:
                    heads = '_' if words is None else ', '.join(map(quoted, words))
                    out += [f'{pad}    {heads} {{', *self.render(arm, form, depth + 2), f'{pad}    }}']
                out.append(pad + '}')
            else:
                _, value, arms, rest = item
                if not value.isidentifier():
                    self.hidden += 1
                    out.append(f'{pad}let h{self.hidden} = {value}')
                    value = f'h{self.hidden}'
                for at, (words, arm) in enumerate(arms):
                    test = ' or '.join(f'{value} == {quoted(word)}' for word in words)
                    out += [f'{pad}{"} else if" if at else "if"} {test} {{', *self.render(arm, form, depth + 1)]
                out += [pad + '} else {', *self.render(rest, form, depth + 1), pad + '}']
        return out

    def calls(self):
        """Lines of main: the function with texts that have an arm and others."""
        rng, out = self.rng, []
        for text in {*rng.sample(self.words, min(6, len(self.words))), 'q', 'ba', 'abz'}:
            literal, name = quoted(text), self.name
            if self.kind == 'str': given = literal
            elif self.kind == 'slice': given = f'view({literal})'
            elif self.kind == 'own': given = f'try copy(view({literal}))'
            elif self.kind == 'rec': given = f'Rec {{ name: try copy(view({literal})), n: 3 }}'
            elif self.kind == 'recmut':
                out += ['{', f'    mut r = Rec {{ name: try copy(view({literal})), n: 3 }}', f'    print("{name}", {name}(mut r) catch -1, add(view(r.name)))', '}']
                continue
            else:
                out += ['{', f'    mut b = try copy(view({literal}))', f'    print("{name}", {name}(mut b) catch -1, add(view(b)))', '}']
                continue
            out.append(f'print("{name}", {name}({given}) catch -1)')
        # A block of its own is written as if true.
        return ['if true {' if line == '{' else line for line in sorted_blocks(out)]


def leaves(body):
    """Whether the statements always end in a jump."""
    if not body: return False
    last = body[-1]
    if isinstance(last, tuple): return all(leaves(arm) for _, arm in last[2]) and leaves(last[3])
    return isinstance(last, str) and last.split()[0] in {'return', 'fail', 'break', 'continue'}


def sorted_blocks(lines):
    """The calls in one order whatever the set gave."""
    blocks, at = [], 0
    while at < len(lines):
        size = 4 if lines[at] == '{' else 1
        blocks.append(lines[at:at + size]); at += size
    return [line for block in sorted(blocks) for line in block]


def quoted(word):
    return '"' + word.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n') + '"'


def program(functions, form):
    main = [line for f in functions for line in f.calls_]
    return '\n'.join([PRELUDE, *(f.text(form) for f in functions), 'fn main() -> Fail!void {',
                      *('    ' + line for line in main), '    print(live_allocations())', '}', ''])


def functions_of(seed):
    rng, found = random.Random(f'text:{seed}'), []
    for index in range(FUNCTIONS):
        function = Function(rng, f'f{index}')
        function.calls_ = function.calls()
        found.append(function)
    return found


def verdict(function, form, folder):
    """The codes that the compiler refuses the function with, alone in a program; empty when it accepts it."""
    from tools.checks.conformance import checked
    path = Path(folder) / f'{form}.crk'
    path.write_text(program([function], form), encoding='utf-8')
    try: checked(path)
    except Exception as error:
        found = getattr(error, 'diagnostics', None)
        if found is None: raise
        return tuple(sorted({d.code for d in found}))
    return ()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seeds', default='0:10')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--show', action='store_true', help='print both forms of the seed and stop')
    parser.add_argument('--backends', default='native,release,clang-wasm,direct-wasm', help='beside the interpreter; none: only check')
    parser.add_argument('--folder', help='where the programs are built (default: the folder for temporary files)')
    args = parser.parse_args(argv)
    low, high = (args.seed, args.seed + 1) if args.seed is not None else map(int, args.seeds.split(':'))
    if args.show:
        for form in ('match', 'if'): print(program(functions_of(low), form))
        return 0
    accepted = failed = 0
    refused = {}
    for seed in range(low, high):
        problems, kept = [], []
        with tempfile.TemporaryDirectory(dir=args.folder) as folder:
            for function in functions_of(seed):
                as_match, as_if = verdict(function, 'match', folder), verdict(function, 'if', folder)
                if as_match != as_if: problems.append(f'{function.name}: match gives {as_match or "accepted"}, if gives {as_if or "accepted"}')
                elif as_match: refused[as_match] = refused.get(as_match, 0) + 1
                else: kept.append(function)
            accepted += len(kept)
            if kept and args.backends != 'none':
                try:
                    wanted = number_programs.run_all(program(kept, 'if'), 1, folder, ())['interpreter'][0]
                    if wanted[0] != 'done' or not wanted[1].endswith('\n0\n'): problems.append(f'the if form gives {wanted[0]} {wanted[1][-60:]!r}')
                    problems += number_programs.differences(program(kept, 'match'), wanted[1], [], folder, backends=tuple(args.backends.split(',')))
                except Exception as error: problems.append(f'{type(error).__name__}: {getattr(error, "stderr", None) or error}'[:1500])
        failed += bool(problems)
        for line in problems: print(f'seed {seed}: {line}', flush=True)
    codes = ', '.join(f'{"+".join(codes)} {count}' for codes, count in sorted(refused.items()))
    print(f'{high - low} programs, {accepted} functions accepted in both forms, refused in both: {codes or "none"}; {failed} programs with a problem')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
