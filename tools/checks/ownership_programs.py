"""Random programs about moves and cleanup, compared with an independent model.

A seed gives one program: owners (a Buffer, records and enums that hold them,
types whose Cleanup impl prints their id, a MustConsume type), nested if, match,
while and for with labels, return, fail, break, continue, defer, try and catch,
moves into calls, records and out again, and replaced fields. Some seeds add more:
locals that get another value, often after a move (renew), references and slices that look into an owner (Generator.view),
records with a `ref` field that refer to an owner or to a part of it (Generator.keep), elements of a
Buffer that are replaced, removed or popped (element), deferred calls that take an owner
(Generator.hand), generic records, enums and
functions, closure literals that borrow owners (literal), closures that own them
and buffers in one arena, and sequential task scopes (scope). A match may give several
variants one arm, whose names lie at other fields in each (matching). Its main calls every
generated function with sixteen numbers, whose bits decide the branches.

The model (class Model) executes the same tree from the rules in SPEC.md
("Ownership", "Evaluation and cleanup", "Destruction order", "Values that must be
consumed", "Closures", "Structured tasks"). It shares nothing with the compiler. It
gives the exact output with every cleanup, or the first wrong step on a path that runs.

- wrong and accepted: a finding (unsound).
- right and accepted: the output must be the model's on the interpreter, native
  with AddressSanitizer (leaks and UBSan too) and, each for a third of the seeds,
  a native release build, Clang Wasm and Direct Wasm.
- right and refused: counted by error code. It measures precision, no failure.

    python3 tools/checks/ownership_programs.py --seeds 0:1000 --jobs 3
    python3 tools/checks/ownership_programs.py --seed 17 --shrink
    python3 tools/checks/ownership_programs.py --seeds 0:200 --tree ../other-checkout
    python3 tools/checks/ownership_programs.py --seeds 0:500 --records --everywhere

Exit code 1 means a finding; each is printed as a reduced program.
"""
import argparse
import base64
import collections
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXITS = {'return', 'fail', 'break', 'continue'}
NUMBERS = range(16)  # the arguments of main's calls: four bits, so four independent branches
STEPS = 15_000

# Owner types. LOGS: destroying the value prints a line. FLAT: only Buffers inside,
# so the value may be moved on one of two paths.
FIELDS = {'P': (('a', 'T'), ('b', 'F')), 'R': (('a', 'B'), ('b', 'B')), 'D': (('a', 'F'),), 'M': (('a', 'F'),),
          'G': (('a', 'F'), ('b', 'F')), 'V': (('a', 'B'), ('b', 'B')), 'H': (('a', 'T'), ('f', 'C'))}
VARIANTS = {'S': {'No': (), 'One': (('0', 'F'),), 'Two': (('a', 'T'), ('b', 'B'))},
            'Q': {'Nil': (), 'Has': (('0', 'B'),)},
            'W': {'Nil': (), 'One': (('0', 'F'),), 'Ab': (('a', 'T'), ('b', 'F')), 'Abc': (('b', 'F'), ('c', 'B'), ('a', 'T')),
                  'Two': (('a', 'F'), ('b', 'F'), ('c', 'T')), 'Bc': (('b', 'B'), ('c', 'F'))},
            'O': {'Nil': (), 'Some': (('0', 'F'),), 'Both': (('0', 'G'),)}}
FLAT = {'B', 'R', 'Q', 'V'}
NAMES = {'T': 'T', 'F': 'F', 'B': 'Buffer(i32)', 'P': 'P', 'R': 'R', 'D': 'D', 'M': 'M', 'S': 'S', 'Q': 'Q', 'W': 'W',
         'L': 'Buffer(F)', 'G': 'Duo(F)', 'V': 'Duo(Buffer(i32))', 'O': 'Opt(F)', 'H': 'H', 'C': 'own fn(i32) -> i32',
         'Z': 'Arena', 'int': 'i32', 'void': 'void'}
OWNERS = tuple(name for name in NAMES if name not in {'Z', 'int', 'void'})
IN_ARENA = {'C', 'H'}  # to make one, the arena s must be in reach
# Where the id of a value is: the fields to follow, then the text that reads the number.
READS = {'T': ((), '.id'), 'F': ((), '.id'), 'B': ((), '[0]'), 'P': (('b',), '.id'), 'R': (('a',), '[0]'),
         'D': (('a',), '.id'), 'M': (('a',), '.id'), 'G': (('a',), '.id'), 'V': (('a',), '[0]'), 'H': (('a',), '.id'),
         'C': ((), '(0)')}
REPLACE = {'P': ('a', 'b'), 'R': ('a', 'b'), 'D': ('a',), 'M': ('a',), 'F': ('data',),
           'G': ('a', 'b'), 'V': ('a', 'b'), 'H': ('a', 'f')}
# Records with a reference field: KeepT { item: ref T, n: i32 }, made by a literal, by keepT(ref x) or inside
# WrapT { k: KeepT, n: i32 }. A function type has no reference, and H holds one.
KEPT = tuple(ty for ty in NAMES if ty not in {'C', 'H', 'Z', 'int', 'void'})
# Functions with a type parameter: the text has one, the model one for each type, such as pickT.
GENERIC = re.compile(r'(pick|flip|first|put|unwrap)[A-Z]')

PRELUDE = '''import "base:cleanup"
import "base:mem"
error E { No = "no" }
type T { id: i32 }
impl cleanup.Cleanup for T { fn cleanup(self: mut Self) { print("~T", self.id) } }
type F { id: i32, data: Buffer(i32) }
impl cleanup.Cleanup for F { fn cleanup(self: mut Self) { print("~F", self.id, self.data[0]) } }
type P { a: T, b: F }
type R { a: Buffer(i32), b: Buffer(i32) }
type D { a: F }
impl cleanup.Cleanup for D { fn cleanup(self: mut Self) { print("~D", self.a.id) } }
type M { a: F }
impl cleanup.MustConsume for M {}
enum S { No, One(F), Two { a: T, b: Buffer(i32) } }
enum Q { Nil, Has(Buffer(i32)) }
enum W {
    Nil, One(F), Ab { a: T, b: F }, Abc { b: F, c: Buffer(i32), a: T }, Two { a: F, b: F, c: T }, Bc { b: Buffer(i32), c: F }
}
fn mkT(id: i32) -> T { return T { id } }
fn mkB(id: i32) -> Buffer(i32) { mut heap = system_allocator() return buffer.fill(mut heap, 2, id) catch { return mkB(id) } }
fn mkF(id: i32) -> F { return F { id, data: mkB(id) } }
fn mkL(id: i32) -> Buffer(F) {
    mut heap = system_allocator()
    mut l = buffer.reserve(F, mut heap, 1) catch { return mkL(id) }
    for k in 0..id % 3 { buffer.push(mut l, mkF(id + 1000 * (k + 1))) catch {} }
    return move l
}
fn atL(x: ref Buffer(F)) -> ref F { return ref x[0] }
type Held(comptime X: Type) { item: ref X }
fn held(comptime X: Type, x: ref X) -> Held(X) { return Held(X) { item: ref x } }
type HeldBuffer(comptime X: Type) { item: ref Buffer(X) }
fn heldBuffer(comptime X: Type, x: ref Buffer(X)) -> HeldBuffer(X) { return HeldBuffer(X) { item: ref x } }
type Duo(comptime X: Type) { a: X, b: X }
enum Opt(comptime X: Type) { Nil, Some(X), Both(Duo(X)) }
fn pick(comptime X: Type, n: i32, x: X, y: X) -> X { if bit(n, 0) { return move x } return move y }
fn flip(comptime X: Type, x: Duo(X)) -> Duo(X) { let Duo(X) { a: v, b: w } = move x return Duo(X) { a: move w, b: move v } }
fn first(comptime X: Type, x: Duo(X)) -> X { let Duo(X) { a: v, b: w } = move x return move v }
fn put(comptime X: Type, x: mut Duo(X), y: X) { x.a = move y print("put", 0) }
fn unwrap(comptime X: Type, x: Opt(X), y: X) -> X {
    match move x { Opt.Nil { return move y } Opt.Some(v) { return move v } Opt.Both(v) { return first(move v) } }
}
fn once(comptime X: Type, f: ref fn(i32) -> X, n: i32) -> X { return f(n) }
fn twice(comptime X: Type, f: ref fn(i32) -> X, n: i32) -> X { let v = f(n) print("again", 0) return f(n + 1) }
fn maybe(comptime X: Type, f: ref fn(i32) -> X, n: i32, y: X) -> X { if bit(n, 0) { return f(n) } return move y }
fn attempt(comptime X: Type, f: ref fn(i32) -> E!X, n: i32) -> E!X { let v = try f(n) print("came", 0) return move v }
type H { a: T, f: own fn(i32) -> i32 }
fn noC(s: mut Arena) -> own fn(i32) -> i32 { return closure_in(mut s, fn [](k: i32) -> i32 { return k }) catch { return noC(mut s) } }
fn mkC(s: mut Arena, id: i32) -> own fn(i32) -> i32 {
    let t = T { id }
    let u = mkF(id)
    return closure_in(mut s, fn [move t, move u](k: i32) -> i32 { return t.id + u.id + k }) catch noC(mut s)
}
fn mkA(s: mut Arena, id: i32) -> Buffer(i32) { return buffer.fill(mut s, 2, id) catch mkB(id) }
fn add(a: i32, b: i32) -> i32 { return a + b }
fn bit(n: i32, k: i32) -> bool { return (n >> k) & 1 == 1 }
fn note(n: i32) { print("note", n) }
'''


def diverges(body):
    """Control never passes the end of this block."""
    return bool(body) and leaves(body[-1])


def leaves(node):
    kind = node[0]
    if kind in EXITS:
        return True
    if kind == 'if':
        return diverges(node[2]) and diverges(node[3])
    if kind == 'match':
        return all(diverges(body) for _, _, body in node[3])
    return kind == 'loop' and not breaks(node[4], node[1], True)


def breaks(body, label, direct):
    """Some break in body ends the loop with this label, whose own body it is when direct."""
    for node in body:
        if node[0] == 'break' and (node[1] == label if node[1] else direct):
            return True
        inner = direct and node[0] not in {'while', 'for', 'loop'}
        if any(breaks(block, label, inner) for block in blocks(node)):
            return True
    return False


def blocks(node):
    kind = node[0]
    if kind == 'if':
        return [node[2], node[3]]
    if kind == 'match':
        return [body for _, _, body in node[3]]
    if kind in {'while', 'for', 'loop'}:
        return [node[4]]
    if kind in {'handler', 'caught', 'tasks'}:
        return [node[-1]]
    return []


NAMING = {'move', 'taken', 'read', 'data', 'ref', 'mut', 'copy', 'set', 'assign', 'part', 'hand', 'some', 'push', 'pop', 'replace', 'swap_remove', 'join'}


def mentions(node, found=None):
    """Names of locals in a statement, a block or an expression, nested ones too."""
    found = set() if found is None else found
    if isinstance(node, (list, tuple)):
        if len(node) > 1 and type(node[0]) is str and node[0] in NAMING and type(node[1]) is str:
            found.add(node[1])
        for part in node:
            if isinstance(part, (list, tuple)):
                mentions(part, found)
    return found


# Program text ---------------------------------------------------------------------------------------------------

class Text:
    """The Crank source of a program: a dict from function name to (parameters, result, fallible, body)."""

    def __init__(self, prefix=''):
        self.prefix = prefix

    def expr(self, e):
        kind = e[0]
        if kind == 'int':
            return str(e[1])
        if kind == 'arg':
            return 'n' if not e[1] else f'n + {e[1]}'
        if kind == 'var':
            return e[1]
        if kind == 'read':
            return self.reading(e[1], e[2])
        if kind == 'data':
            return f'{e[1]}.data[0]'
        if kind == 'new':
            return f'mk{e[1]}({"mut s, " if e[1] in {"C", "A"} else ""}{e[2]})'
        if kind == 'temp':
            return self.reading(f'({self.expr(e[2])})' if e[2][0] == 'try' else self.expr(e[2]), e[1])
        if kind == 'move':
            return f'move {e[1]}'
        if kind == 'taken':
            return f'move {e[1]}.{e[3]}'
        if kind in {'ref', 'mut', 'copy'}:
            return f'{kind} {e[1]}'
        if kind == 'some':
            return f'{e[1]}.len > 0'
        if kind == 'pop':
            return f'(buffer.pop(mut {e[1]}) catch {self.expr(e[2])})'
        if kind in {'replace', 'swap_remove'}:
            at = '0' if e[2] == 'first' else f'{e[1]}.len - 1'
            return f'buffer.{kind}(mut {e[1]}, {at}{", " + self.expr(e[3]) if kind == "replace" else ""})'
        if kind == 'closure':
            sums = ' + '.join(self.reading(name, ty) for (_, name), ty in zip(e[1], e[2]))
            return f'(closure_in(mut s, fn [{", ".join(map(self.expr, e[1]))}](k: i32) -> i32 {{ return {sums} + k }}) catch noC(mut s))'
        if kind == 'join':
            return f'try task.join(move {e[1]})'
        if kind == 'with':
            _, callee, result, captures, body, arguments = e
            head = f'fn [{", ".join(map(self.expr, captures))}](n: i32) -> {"E!" * (callee == "attempt")}{NAMES[result]} {{'
            return f'{callee}({head}\n' + '\n'.join(self.block(body, 3)) + f'\n        }}, {", ".join(map(self.expr, arguments))})'
        if kind == 'make':
            return self.record(e)
        if kind == 'call':
            return f'{self.name(e[1])}({", ".join(map(self.expr, e[2]))})'
        if kind == 'try':
            return f'try {self.expr(e[1])}'
        if kind == 'catch':
            return f'({self.expr(e[1])} catch {self.expr(e[2])})'
        if kind == 'bit':
            return f'bit(n, {e[1]})'
        if kind in {'is', 'less'}:
            return f'{e[1]} {"==" if kind == "is" else "<"} {e[2]}'
        if kind == 'over':
            return f'{self.expr(e[1])} > {e[2]}'
        if kind == 'not':
            return f'!({self.expr(e[1])})'
        return f'({self.expr(e[1])} {kind} {self.expr(e[2])})'  # and, or

    def reading(self, place, ty):
        if ty == 'L':
            return f'{place}.len as i32'
        fields, read = READS[ty]
        return place + ''.join('.' + field for field in fields) + read

    def record(self, e):
        _, ty, variant, parts = e
        if variant is None:
            return f'{NAMES[ty]} {{ {", ".join(f"{name}: {self.expr(part)}" for (name, _), part in zip(FIELDS[ty], parts))} }}'
        fields, ty = VARIANTS[ty][variant], NAMES[ty]
        if not fields:
            return f'{ty}.{variant}'
        if fields[0][0] == '0':
            return f'{ty}.{variant}({self.expr(parts[0])})'
        return f'{ty}.{variant} {{ {", ".join(f"{name}: {self.expr(part)}" for (name, _), part in zip(fields, parts))} }}'

    def name(self, name):
        generic = GENERIC.fullmatch(name)
        return generic[1] if generic else self.prefix + name if re.fullmatch(r'f\d+|drive', name) else name

    def block(self, body, depth):
        return [line for node in body for line in self.statement(node, depth)]

    def nested(self, head, body, depth, tail='}'):
        return [f'{"    " * depth}{head} {{', *self.block(body, depth + 1), '    ' * depth + tail]

    def statement(self, s, depth):
        pad, kind = '    ' * depth, s[0]
        if kind == 'let':
            return [f'{pad}{"mut" if s[2] else "let"} {s[1]} = {self.expr(s[4])}']
        if kind == 'view':
            _, name, (_, root, how) = s[:3]
            if how.startswith('keep:'):  # the name is that of the field, such as w3.item: what is read through
                _, form, ty, field = how.split(':')
                place = f'ref {root}.{field}' if field else f'ref {root}'
                local = name.split('.')[0]
                if form == 'generic':
                    return [f'{pad}let {local} = Held({NAMES[ty]}) {{ item: {place} }}']
                if form in {'held', 'heldBuffer'}:
                    return [f'{pad}let {local}Original = {form}({place})', f'{pad}let {local} = {local}Original']
                made = f'keep{ty}({place})' if form == 'call' else f'Keep{ty} {{ item: {place}, n: 0 }}'
                return [f'{pad}let {local} = ' + (f'Wrap{ty} {{ k: {made}, n: 1 }}' if form == 'wrap' else made)]
            return [f'{pad}let {name} = ' + (f'{root}{how}[0..1]' if how in {'', '.data'} else f'{how}(ref {root})')]
        if kind == 'tasks':
            return self.nested('try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all)', s[1], depth)
        if kind == 'spawn':
            return [f'{pad}let {s[1]} = try spawn tasks, {self.expr(s[2])}']
        if kind == 'push':
            return [f'{pad}buffer.push(mut {s[1]}, {self.expr(s[2])}) catch {{}}']
        if kind == 'print':
            return [f'{pad}print("p", {self.expr(s[1])})']
        if kind == 'say':
            return [f'{pad}print("{s[1]}", {s[2]})']
        if kind == 'live':
            return [f'{pad}print("live", live_allocations())']
        if kind == 'do':
            # A line that starts with a parenthesis would continue the line above it.
            text = self.expr(s[1])
            return [pad + (text[1:-1] if s[1][0] in {'catch', 'pop', 'closure'} else text)]
        if kind == 'set':
            return [f'{pad}{s[1]}.{s[2]} = {self.expr(s[3])}']
        if kind == 'assign':
            return [f'{pad}{s[1]} = {self.expr(s[2])}']
        if kind == 'if':
            lines = self.nested(f'if {self.expr(s[1])}', s[2], depth)
            if s[3]:
                lines[-1] = pad + '} else {'
                lines += [*self.block(s[3], depth + 1), pad + '}']
            return lines
        if kind == 'match':
            shown = 'borrow ' + s[2][1] if s[1] == 'ref' else self.expr(s[2])
            lines = [f'{pad}match {f"({shown})" if s[2][0] == "make" else shown} {{']
            for variant, names, body in s[3]:
                lines += self.nested(self.pattern(s[4], variant, names), body, depth + 1)
            return [*lines, pad + '}']
        if kind in {'while', 'loop', 'for'}:
            _, label, index, count, body, _ = s
            label = f'{label}: ' if label else ''
            if kind == 'for':
                # Over a range the loop variable may not have the name of an owner; over an array it may.
                values = f'([{count}]i32 {{ {", ".join(map(str, range(count)))} }})' if "'" in index else f'0..{count}'
                return self.nested(f'{label}for {index} in {values}', body, depth)
            head = f'{label}while true' if kind == 'loop' else f'{label}while {self.expr(s[5])}'
            lines = self.nested(head, body, depth)
            return [f'{pad}mut {index} = 0', lines[0], f'{pad}    {index} += 1', *lines[1:]]
        if kind in {'break', 'continue'}:
            return [f'{pad}{kind}{" " + s[1] if s[1] else ""}']
        if kind == 'return':
            return [f'{pad}return{" " + self.expr(s[1]) if s[1] else ""}']
        if kind == 'fail':
            return [f'{pad}fail E.No']
        if kind == 'defer':
            return [f'{pad}defer {self.expr(s[1])}']
        if kind == 'handler':
            _, name, mutable, _, call, short, body = s
            head = f'{"mut" if mutable else "let"} {name} = {self.expr(call)} catch'
            if short and len(body) == 1 and body[0][0] in EXITS:
                return [f'{pad}{head} {self.statement(body[0], 0)[0]}']
            return self.nested(f'{head} |e|' if short else head, body, depth)
        if kind == 'caught':
            return self.nested(f'{self.expr(s[1])} catch', s[2], depth)
        _, ty, names, value = s  # split
        fields = ', '.join(f'{field}: {name}' for (field, _), name in zip(FIELDS[ty], names))
        return [f'{pad}let {NAMES[ty]} {{ {fields} }} = {self.expr(value)}']

    @staticmethod
    def pattern(ty, variant, names):
        if variant == '_':
            return '_'
        if isinstance(variant, tuple):  # an arm of several variants
            return ', '.join(Text.pattern(ty, one, bound) for one, bound in zip(variant, names))
        fields, ty = VARIANTS[ty][variant], NAMES[ty].split('(')[0]
        if not fields:
            return f'{ty}.{variant}'
        if fields[0][0] == '0':
            return f'{ty}.{variant}({names[0] or "_"})'
        return f'{ty}.{variant} {{ {", ".join(f"{field}: {name or chr(95)}" for (field, _), name in zip(fields, names))} }}'

    def functions(self, program):
        lines = []
        for name, (parameters, result, fallible, body) in program.items():
            shown = ''.join(f', {parameter}: {"" if mode == "own" else mode + " "}{NAMES[ty]}' for parameter, ty, mode in parameters)
            arrow = '' if result == 'void' and not fallible else f' -> {"E!" if fallible else ""}{NAMES[result]}'
            lines += self.nested(f'fn {self.name(name)}(n: i32{shown}){arrow}', body, 0)
        # A name such as x3'12 is x3 in the text: the number after the quote keeps shadowed names apart.
        return re.sub(r"'\d+", '', '\n'.join(lines)) + '\n'


def helpers():
    """eatX, endX, lookX, noteX, passX, testX and pokeX as trees, so the model runs them like any other function."""
    found = {}
    for ty in OWNERS:
        if ty in VARIANTS:
            arms = [(variant, tuple(f'v{i}' for i, _ in enumerate(fields)),
                     [('print', ('read', f'v{len(fields) - 1}', fields[-1][1]) if fields else ('int', 0))])
                    for variant, fields in VARIANTS[ty].items()]
            look = [('match', 'ref', ('ref', 'x'), arms, ty)]
        else:
            look = [('print', ('read', 'x', ty))]
        if ty == 'M':
            found['eatM'] = [('x', ty, 'own')], 'int', False, [('split', 'M', ('v',), ('move', 'x')), ('return', ('read', 'v', 'F'))]
        else:
            found['eat' + ty] = [('x', ty, 'own')], 'int', False, [*look, ('say', 'eat', 0), ('return', ('int', 7))]
        ending = [('split', 'M', ('v',), ('move', 'x')), ('print', ('read', 'v', 'F'))] if ty == 'M' else look
        found['end' + ty] = [('x', ty, 'own')], 'void', False, [*ending, ('say', 'end', 0)]
        found['look' + ty] = [('x', ty, 'ref')], 'int', False, [*look, ('return', ('int', 5))]
        found['note' + ty] = [('x', ty, 'ref')], 'void', False, [('say', 'note', 0), *look]
        found['pass' + ty] = [('x', ty, 'own')], ty, False, [('say', 'pass', 0), ('return', ('move', 'x'))]
        if ty != 'M':  # the one that can fail, and the one that uses its n
            found['test' + ty] = ([('x', ty, 'own')], 'int', True,
                                  [('if', ('bit', 0), [('fail',)], []), *look, ('say', 'test', 0), ('return', ('int', 3))])
        if ty in REPLACE:
            field = REPLACE[ty][0]
            kind = 'B' if ty == 'F' else dict(FIELDS[ty])[field]
            found['poke' + ty] = [('x', ty, 'mut')], 'void', False, [('set', 'x', field, ('new', kind, 900)), ('say', 'poke', 0)]
    return found


def generics():
    """The functions with a type parameter as trees, one for each type they are used with."""
    found, leave = {}, lambda name: ('return', ('move', name))
    for ty in sorted(set(OWNERS) - {'M', 'C'}):  # a function type is no type argument
        found['pick' + ty] = [('x', ty, 'own'), ('y', ty, 'own')], ty, False, [('if', ('bit', 0), [leave('x')], []), leave('y')]
    for ty, duo in (('F', 'G'), ('B', 'V')):
        split = 'split', duo, ('v', 'w'), ('move', 'x')
        found['flip' + ty] = [('x', duo, 'own')], duo, False, [split, ('return', ('make', duo, None, (('move', 'w'), ('move', 'v'))))]
        found['first' + ty] = [('x', duo, 'own')], ty, False, [split, leave('v')]
        found['put' + ty] = ([('x', duo, 'mut'), ('y', ty, 'own')], 'void', False,
                             [('set', 'x', 'a', ('move', 'y')), ('say', 'put', 0)])
    arms = [('Nil', (), [leave('y')]), ('Some', ('v',), [leave('v')]),
            ('Both', ('v',), [('return', ('call', 'firstF', (('move', 'v'),)))])]
    found['unwrapF'] = [('x', 'O', 'own'), ('y', 'F', 'own')], 'F', False, [('match', 'own', ('move', 'x'), arms, 'O')]
    return found


# What the functions that take a closure f do; invoke k is f(n + k).
CALLEES = {'once': [('return', ('invoke', 0))],
           'twice': [('let', 'v', False, None, ('invoke', 0)), ('say', 'again', 0), ('return', ('invoke', 1))],
           'maybe': [('if', ('bit', 0), [('return', ('invoke', 0))], []), ('return', ('hand', 'y'))],
           'attempt': [('let', 'v', False, None, ('try', ('invoke', 0))), ('say', 'came', 0), ('return', ('hand', 'v'))]}
HELPERS = helpers()
GENERICS = generics()


def parts():
    """fn partP_a(x: ref P) -> ref T and the like: a reference to a part of an owner."""
    return ''.join(f'fn part{ty}_{field}(x: ref {NAMES[ty]}) -> ref {NAMES[part]} {{ return ref x.{field} }}\n'
                   for ty, fields in FIELDS.items() for field, part in fields if part != 'C')


def keeps():
    """type KeepT, fn keepT and type WrapT for each type that a reference field may refer to."""
    return ''.join(f'type Keep{ty} {{ item: ref {NAMES[ty]}, n: i32 }}\n'
                   f'fn keep{ty}(x: ref {NAMES[ty]}) -> Keep{ty} {{ return Keep{ty} {{ item: ref x, n: 1 }} }}\n'
                   f'type Wrap{ty} {{ k: Keep{ty}, n: i32 }}\n' for ty in KEPT)


def units():
    """(name, text) of each type and function the generated functions may need."""
    # Most helpers take no n; the shared form above gives each function one.
    text = PRELUDE + ''.join(Text().functions({name: helper}).replace('(n: i32, ', '(n: i32, ' if name[:4] == 'test' else '(')
                             for name, helper in HELPERS.items()) + parts() + keeps()
    found = []
    for line in text.splitlines()[2:]:
        head = re.match(r'(?:type|enum|error|fn) (\w+)', line)
        if head:
            found.append([head[1], line + '\n'])
        else:
            found[-1][1] += line + '\n'  # an impl, or the body of a function
    return found


UNITS = units()


def source(programs, numbers=NUMBERS):
    """One file for {prefix: program}; main runs them one after the other."""
    body = ''.join(Text(prefix).functions(program) for prefix, program in programs.items())
    main = ''
    for prefix, program in programs.items():
        if program['drive'][0]:  # one arena for all calls
            calls = ''.join(f'    {prefix}drive({n}, mut s)\n' for n in numbers)
            body += (f'fn {prefix}opened() -> mem.ArenaError!void {{\n    mut heap = system_allocator()\n'
                     f'    mut s = try arena(mut heap, 1048576)\n{calls}    print("rest", arena_remaining(mut s) > 0)\n}}\n')
            main += f'    {prefix}opened() catch {{ print("no arena") }}\n'
        else:
            main += ''.join(f'    {prefix}drive({n})\n' for n in numbers)
        main += '    print("end", live_allocations())\n'
    body += f'fn main() {{\n{main}}}\n'
    words, used = set(re.findall(r'\w+', body)), {}
    while missing := [unit for unit in UNITS if unit[0] in words and unit[0] not in used]:
        for name, text in missing:
            used[name] = text
            words |= set(re.findall(r'\w+', text))
    imports = PRELUDE.splitlines(True)[:2]
    if 'task_scope' in words:
        imports.append('import "base:task"\n')
        used['E'] = 'error E { include task.Error, No = "no" }\n'
    return ''.join(imports + [used[name] for name, _ in UNITS if name in used]) + body


# The model ------------------------------------------------------------------------------------------------------

class Wrong(Exception):
    """The program does something no accepted program may do, on a path that runs."""

    def __init__(self, reason, name):
        super().__init__(f'{reason}: {name}')
        self.reason, self.name = reason, name


class Endless(Exception):
    """Too many steps: the program says nothing."""


class Leave(Exception):
    """Control leaves blocks: how is return, fail, break or continue."""

    def __init__(self, how, value=None):
        super().__init__(how)
        self.how, self.value = how, value


class Value:
    """An owner in memory. parts are its owning fields in declaration order, or the elements of L."""
    __slots__ = ('ty', 'id', 'parts', 'variant', 'gone')

    def __init__(self, ty, number=0, parts=(), variant=None):
        self.ty, self.id, self.parts, self.variant, self.gone = ty, number, list(parts), variant, False


class Slot:
    __slots__ = ('name', 'value', 'borrowed', 'source', 'changes', 'seen')

    def __init__(self, name, value, borrowed=False, source=None):
        # source: the slot whose value this one looks into: a view, a payload of match borrow, a capture.
        # changes counts what was written into the value; a view sees only the state it was made in.
        self.name, self.value, self.borrowed, self.source = name, value, borrowed, source
        self.changes, self.seen = 0, source.changes if source else 0


FAILED = object()


class Model:
    def __init__(self, program):
        self.functions = {**HELPERS, **GENERICS, **program}
        self.out, self.buffers, self.steps = [], 0, 0
        self.env, self.n, self.late = {}, 0, []
        self.closure = None  # what f is in a function of CALLEES: (slots of the captures, body)
        self.after = {}  # block -> the names that its statements from each index on mention

    def run(self, numbers):
        arena = [Value('Z')] if self.functions['drive'][0] else []
        self.buffers += len(arena)
        for number in numbers:
            self.call('drive', number, arena)
        if arena:
            self.out.append('rest true')
            self.buffers -= 1
        self.out.append(f'end {self.buffers}')
        return '\n'.join(self.out) + '\n'

    # Values

    def new(self, ty, number):
        if ty == 'T':
            return Value('T', number)
        if ty == 'F':
            return Value('F', number, [self.new('B', number)])
        self.buffers += 1
        if ty == 'C':
            return Value('C', 2 * number, [self.new('T', number), self.new('F', number)])
        if ty == 'L':
            return Value('L', 0, [self.new('F', number + 1000 * (k + 1)) for k in range(number % 3)])
        if ty == 'A':
            ty = 'B'  # the arena is only another place for it
        return Value(ty, number)

    def destroy(self, value):
        """The value ends here: its own Cleanup, then its owning fields in reverse order (elements ascending).

        The captures of a closure end in reverse as well: its environment is a record. SPEC.md says "in
        capture order" at "Escaping closures"; every backend does the reverse (found 2026-12-24).
        """
        assert not value.gone, 'the model destroyed a value twice'
        value.gone = True
        if value.ty == 'T':
            self.out.append(f'~T {value.id}')
        elif value.ty == 'F':
            self.out.append(f'~F {value.id} {value.parts[0].id}')
        elif value.ty == 'D':
            self.out.append(f'~D {value.parts[0].id}')
        for part in value.parts if value.ty == 'L' else reversed(value.parts):
            self.destroy(part)
        if value.ty in {'B', 'L', 'C'}:
            self.buffers -= 1

    def ends(self, value, name, failing):
        """An implicit destruction: not allowed for M unless an error leaves the function."""
        if value.ty == 'M' and not failing:
            raise Wrong('not consumed', name)
        self.destroy(value)

    @staticmethod
    def number(value, ty):
        for field in READS[ty][0] if ty != 'L' else ():
            value = value.parts[[name for name, _ in FIELDS[ty]].index(field)]
        return len(value.parts) if ty == 'L' else value.id

    # Functions and blocks

    def call(self, name, number, arguments):
        parameters, _, _, body = self.functions[name]
        return self.frame(number, body, [Slot(parameter, value, mode != 'own')
                                         for (parameter, _, mode), value in zip(parameters, arguments)])

    def frame(self, number, body, slots, closure=None):
        outer = self.env, self.n, self.late, self.closure
        self.env, self.n, self.late, self.closure = {slot.name: slot for slot in slots}, number, [], closure
        given = [slot for slot in slots if not slot.borrowed and isinstance(slot.value, Value)]
        try:
            self.block(body, given)
            result = None
        except Leave as leave:
            result = FAILED if leave.how == 'fail' else leave.value
        self.env, self.n, self.late, self.closure = outer
        return result

    def block(self, body, owners=(), scope=False):
        """Run a block. owners are bound already: parameters, or the payload an arm of a match binds.

        At the end of a task scope the tasks that no statement joined are joined in the order of their spawns.
        """
        owners, deferred, late = list(owners), [], len(self.late)
        kept = set()  # names a pending defer uses
        try:
            if owners and owners[0].name.startswith('@'):
                self.last_uses(owners, body, 0, kept)
            for index, node in enumerate(body):
                def settle(still=()):
                    # Some statements are several steps, and an owner may end after the first one.
                    self.last_uses(owners, body, index + 1, kept | mentions(still))

                self.statement(node, owners, deferred, settle)
                if node[0] == 'defer':
                    kept |= mentions(node)
                self.last_uses(owners, body, index + 1, kept)
            if scope and any(node[0] == 'spawn' and self.env[node[1]].value is FAILED for node in body):
                raise Leave('fail', 'try')
        except Leave as leave:
            self.exit(owners, deferred, late, leave.how)
            raise
        self.exit(owners, deferred, late, 'end')

    def last_uses(self, owners, body, following, kept):
        """After a statement, end the block's owners that nothing after it names, newest first."""
        if not owners:
            return
        after = self.after.get(id(body))
        if after is None:
            after = [set()]
            for node in reversed(body):
                after.append(after[-1] | mentions(node))
            self.after[id(body)] = after = after[::-1]
        later = after[following] | kept
        for name in tuple(later):  # a view keeps what it looks into
            slot = self.env.get(name)
            while slot is not None and slot.source is not None:
                slot = slot.source
                later.add(slot.name)
        for slot in reversed(list(owners)):
            if slot.name not in later:
                owners.remove(slot)
                if slot.value is not None:
                    value, slot.value = slot.value, None
                    if value.ty == 'M':
                        # Whether this was allowed depends on how the block is left.
                        self.late.append(slot.name)
                    self.destroy(value)

    def exit(self, owners, deferred, late, how):
        for call in reversed(deferred):
            self.full(call)
        for slot in reversed(owners):
            if slot.value is not None:
                value, slot.value = slot.value, None
                self.ends(value, slot.name, how == 'fail')
        if how != 'fail' and len(self.late) > late:
            raise Wrong('not consumed', self.late[late])
        del self.late[late:]

    @contextmanager
    def holding(self, name='a temporary'):
        """The values of a full statement that nothing else owns yet; what is left ends with it."""
        held = []
        try:
            yield held
        except Leave as leave:
            self.drop_held(held, 0, leave.how == 'fail', name)
            raise
        self.drop_held(held, 0, False, name)

    def full(self, expression, wanted=False):
        """Evaluate a full expression and end its temporaries."""
        with self.holding() as held:
            value = self.expr(expression, held)
            if wanted and isinstance(value, Value):
                held.remove(value)
        return value

    def drop_held(self, held, mark, failing=False, name='a temporary'):
        while len(held) > mark:
            self.ends(held.pop(), name, failing)

    def slot(self, name):
        slot = self.env[name]
        if slot.value is None:
            raise Wrong('use after move', name)
        view = slot
        while view.source is not None:
            if view.source.value is None:
                raise Wrong('use of a view whose owner was moved', name)
            if view.source.changes != view.seen:
                raise Wrong('use of a view whose owner was changed', name)
            view = view.source
        return slot

    def changed(self, name):
        slot = self.slot(name)
        slot.changes += 1
        return slot.value

    def element(self, e, held):
        """buffer.replace and buffer.swap_remove."""
        self.slot(e[1])
        value = self.expr(e[3], held) if e[0] == 'replace' else None
        elements = self.changed(e[1]).parts
        if not elements:
            raise Wrong('an index outside', e[1])
        at = 0 if e[2] == 'first' else len(elements) - 1
        old = elements[at]
        if value is None:
            value = elements.pop()
            if at == len(elements):
                return old
        else:
            held.remove(value)
        elements[at] = value
        return old

    def statement(self, s, owners, deferred, settle):
        self.steps += 1
        if self.steps > STEPS:
            raise Endless
        kind = s[0]

        def bind(name, value):
            self.env[name] = slot = Slot(name, value)
            if isinstance(value, Value):
                owners.append(slot)

        if kind == 'let':
            bind(s[1], self.full(s[4], True))
        elif kind == 'view':
            _, root, how = s[2]
            source = self.slot(root)
            value = source.value
            if how == 'atL':
                if not value.parts:
                    raise Wrong('an index outside', root)
                value = value.parts[0]
            elif how == '.data':
                value = value.parts[0]
            elif how.startswith('keep:'):  # a record that refers to the owner, or to one field of it
                field = how.split(':')[3]
                if field:
                    value = value.parts[[name for name, _ in FIELDS[value.ty]].index(field)]
            elif how:
                value = value.parts[[name for name, _ in FIELDS[value.ty]].index(how.split('_')[1])]
            self.env[s[1]] = Slot(s[1], value, True, source)
        elif kind == 'tasks':
            self.block(s[1], scope=True)
        elif kind == 'spawn':  # sequential: the task runs here, and its error waits in the handle
            bind(s[1], self.full(s[2], True))
        elif kind == 'push':
            self.slot(s[1])
            value = self.full(s[2], True)
            self.changed(s[1]).parts.append(value)
        elif kind == 'print':
            with self.holding() as held:
                self.out.append(f'p {self.integer(s[1], held)}')
        elif kind == 'say':
            self.out.append(f'{s[1]} {s[2]}')
        elif kind == 'live':
            self.out.append(f'live {self.buffers}')
        elif kind == 'do':
            self.full(s[1])
        elif kind == 'set':
            value = self.full(s[3], True)
            place = self.changed(s[1])
            at = 0 if place.ty == 'F' else [name for name, _ in FIELDS[place.ty]].index(s[2])
            old, place.parts[at] = place.parts[at], value
            self.destroy(old)
        elif kind == 'assign':
            value, slot = self.full(s[2], True), self.env[s[1]]
            old, slot.value = slot.value, value
            slot.changes += 1
            if old is not None:
                self.ends(old, s[1], False)
        elif kind == 'if':
            # The temporaries of the condition end with the whole statement.
            with self.holding() as held:
                try:
                    self.block(s[2] if self.expr(s[1], held) else s[3])
                except Leave as leave:
                    if leave.value != 'try':
                        # As for return: no end of the statement, so they are the newest owners of the block.
                        owners += [Slot('a temporary', temporary) for temporary in held]
                        held.clear()
                    raise
        elif kind == 'match':
            self.match(s)
        elif kind in {'while', 'for', 'loop'}:
            if kind != 'for':
                settle(still=s)  # its counter is a statement of its own: a parameter nobody uses ends there
            self.loop(s)
        elif kind in {'break', 'continue'}:
            raise Leave(kind, s[1])
        elif kind == 'return':
            if not s[1]:
                raise Leave('return')
            # The statement has no end: its temporaries leave as the newest owners of the block,
            # after its defers. SPEC.md does not say so; the backends agree on it.
            held = []
            try:
                value = self.expr(s[1], held)
            except Leave:
                self.drop_held(held, 0, True)
                raise
            if isinstance(value, Value):
                held.remove(value)
            owners += [Slot('a temporary', temporary) for temporary in held]
            raise Leave('return', value)
        elif kind == 'fail':
            raise Leave('fail')
        elif kind == 'defer':
            deferred.append(s[1])
        elif kind == 'handler':
            value = self.full(s[4], True)
            settle(still=s[6])
            if value is FAILED:
                self.block(s[6])
                raise AssertionError('a handler reached its end')
            settle()
            bind(s[1], value)
        elif kind == 'caught':
            failed = self.full(s[1]) is FAILED
            settle(still=s[2])
            if failed:
                self.block(s[2])
        else:  # split
            value = self.full(s[3], True)
            value.gone = True
            for name, part in zip(s[2], value.parts):
                bind(name, part)

    def loop(self, s):
        kind, label, index, count, body, condition = s
        turn = 0
        while True:
            self.steps += 1
            if self.steps > STEPS:
                raise Endless
            self.env[index] = Slot(index, turn)
            if kind == 'for' and turn >= count or kind == 'while' and not self.full(condition):
                return
            turn += 1
            if kind != 'for':
                self.env[index].value = turn
            try:
                self.block(body)
            except Leave as leave:
                if leave.how not in {'break', 'continue'} or leave.value not in {None, label}:
                    raise
                if leave.how == 'break':
                    return

    def match(self, s):
        _, mode, scrutinee, arms, ty = s
        if mode == 'ref':
            source = self.slot(scrutinee[1])
            value = source.value
        else:
            value = self.full(scrutinee, True)
        declared = None
        for variant, names, body in arms:
            if isinstance(variant, tuple) and value.variant in variant:
                declared = [name for name in names[0] if name]  # the first pattern declares the names of all
                names = names[variant.index(value.variant)]
                break
            if variant in {'_', value.variant}:
                break
        else:
            raise AssertionError('no arm for ' + value.variant)
        if mode == 'ref':
            for name, part in zip(names, value.parts):
                if name:
                    self.env[name] = Slot(name, part, True, source)
            self.block(body)
            return
        if not any(names):
            # Nothing is taken out: the value ends whole, before the body.
            self.destroy(value)
            self.block(body)
            return
        value.gone = True
        if declared:  # what the pattern drops ends first, then the names are there
            for name, part in reversed([*zip(names, value.parts)]):
                if not name:
                    self.destroy(part)
            owners = [Slot(name, value.parts[names.index(name)]) for name in declared]
            self.env.update((slot.name, slot) for slot in owners)
            self.arm(body, owners)
            return
        owners = []
        for number, (name, part) in enumerate(zip(names, value.parts)):
            slot = Slot(name or f'_{number}', part)
            if name:
                self.env[name] = slot
            owners.append(slot)
        self.arm(body, owners)

    def arm(self, body, owners):
        """The payload is bound before the first statement, so what the arm never names ends there."""
        marker = Slot('@arm', None)
        self.block(body, [marker, *owners])

    # Expressions. held: the statement's temporaries and the operands that wait for later ones, in creation order.

    def expr(self, e, held):
        kind = e[0]
        if kind == 'int':
            return e[1]
        if kind == 'arg':
            return self.n + e[1]
        if kind == 'var':
            return self.env[e[1]].value
        if kind == 'read':
            return self.number(self.slot(e[1]).value, e[2])
        if kind == 'data':
            return self.slot(e[1]).value.parts[0].id
        if kind == 'temp':
            return self.number(self.expr(e[2], held), e[1])
        if kind == 'ref':
            return self.slot(e[1]).value
        if kind == 'mut':
            return self.changed(e[1])
        if kind == 'some':
            return bool(self.slot(e[1]).value.parts)
        if kind == 'taken':  # move x.a: x is taken apart, and its other fields end at once
            slot = self.slot(e[1])
            if slot.borrowed:
                raise Wrong('move of a borrowed value', e[1])
            value, slot.value = slot.value, None
            value.gone = True
            at = [name for name, _ in FIELDS[e[2]]].index(e[3])
            for number in reversed(range(len(value.parts))):
                if number != at:
                    self.destroy(value.parts[number])
            held.append(value.parts[at])
            return value.parts[at]
        if kind == 'pop':
            elements = self.changed(e[1]).parts
            if not elements:
                return self.operand(e[2], held)
            held.append(value := elements.pop())
            return value
        if kind in {'replace', 'swap_remove'}:
            held.append(value := self.element(e, held))
            return value
        if kind == 'closure':
            parts = [self.expr(part, held) for part in e[1]]
            for part in parts:
                held.remove(part)
            self.buffers += 1
            held.append(value := Value('C', sum(self.number(part, ty) for part, ty in zip(parts, e[2])), parts))
            return value
        if kind == 'with':
            return self.lent(e, held)
        if kind == 'join':
            handle, value = self.slot(e[1]), self.env[e[1]].value
            handle.value = None
            if value is FAILED:
                raise Leave('fail', 'try')
            if isinstance(value, Value):
                held.append(value)
            return value
        if kind == 'invoke':
            slots, body = self.closure
            value = self.frame(self.n + e[1], body, [Slot(slot.name, slot.value, True, slot.source) for slot in slots if self.fresh(slot)])
            if isinstance(value, Value):
                held.append(value)
            return value
        if kind == 'hand':  # a move, of a number too
            slot = self.env[e[1]]
            if isinstance(slot.value, Value):
                return self.expr(('move', e[1]), held)
            return slot.value
        if kind == 'new':
            held.append(value := self.new(e[1], e[2]))
            return value
        if kind == 'move':
            slot = self.slot(e[1])
            if slot.borrowed:
                raise Wrong('move of a borrowed value', e[1])
            held.append(value := slot.value)
            slot.value = None
            return value
        if kind == 'make':
            parts = [self.expr(part, held) for part in e[3]]
            for part in parts:
                held.remove(part)
            held.append(value := Value(e[1], 0, parts, e[2]))
            return value
        if kind == 'call':
            return self.calling(e, held)
        if kind == 'try':
            value = self.expr(e[1], held)
            if value is FAILED:
                raise Leave('fail', 'try')
            return value
        if kind == 'catch':
            value = self.expr(e[1], held)
            return self.operand(e[2], held) if value is FAILED else value
        if kind == 'bit':
            return self.n >> e[1] & 1 == 1
        if kind == 'is':
            return self.env[e[1]].value == e[2]
        if kind == 'less':
            return self.env[e[1]].value < e[2]
        if kind == 'over':
            return self.integer(e[1], held) > e[2]
        if kind == 'not':
            return not self.expr(e[1], held)
        left = self.expr(e[1], held)
        return self.operand(e[2], held) if left == (kind == 'and') else left

    def fresh(self, capture):
        """A captured place is still what it was when the call began."""
        if isinstance(capture.value, Value):
            source = capture.source
            if source.value is None or source.changes != capture.seen:
                raise Wrong('use of a capture whose owner was moved or changed', capture.name)
        return True

    def lent(self, e, held):
        """A call of a function that takes a closure literal; the captures are its first arguments."""
        _, callee, _, captures, body, arguments = e
        slots = []
        for how, name in captures:
            if how == 'copy':
                slots.append(Slot(name, self.env[name].value, True))
            else:
                value = self.changed(name) if how == 'mut' else self.slot(name).value
                slots.append(Slot(name, value, True, self.env[name]))
        given = [self.expr(argument, held) for argument in arguments]
        for value in given:
            if isinstance(value, Value):
                held.remove(value)
        value = self.frame(given[0], CALLEES[callee], [Slot('y', value) for value in given[1:]], (slots, body))
        if isinstance(value, Value):
            held.append(value)
        return value

    def integer(self, e, held):
        value = self.expr(e, held)
        if type(value) is not int:
            raise TypeError('a number is expected')
        return value

    def operand(self, e, held):
        """The right side of and, or and catch: its temporaries end with it."""
        mark = len(held)
        value = self.expr(e, held)
        if isinstance(value, Value):
            held.remove(value)
        self.drop_held(held, mark)
        if isinstance(value, Value):
            held.append(value)
        return value

    def calling(self, e, held):
        name, arguments = e[1], [self.expr(argument, held) for argument in e[2]]
        for given, value in zip(e[2], arguments):
            if given[0] in {'ref', 'mut'}:
                self.slot(given[1])  # a later argument may not have moved it
            elif isinstance(value, Value):
                held.remove(value)
        if name == 'add':
            return arguments[0] + arguments[1]
        if name == 'note':
            self.out.append(f'note {arguments[0]}')
            return None
        if name[:4] not in {'pick', 'test'} and (name in HELPERS or name in GENERICS):
            value = self.call(name, 0, arguments)
        else:
            value = self.call(name, arguments[0], arguments[1:])
        if isinstance(value, Value):
            held.append(value)
        return value


def judge(program, numbers=NUMBERS):
    """('right', output), ('wrong', reason) or ('endless', '')."""
    try:
        return 'right', Model(program).run(numbers)
    except Wrong as wrong:
        return 'wrong', wrong.reason
    except Endless:
        return 'endless', ''


# The generator --------------------------------------------------------------------------------------------------

class Var:
    __slots__ = ('name', 'ty', 'mode', 'mutable', 'loops', 'deferred', 'hidden', 'handed')

    def __init__(self, name, ty, mode, mutable, loops):
        self.name, self.ty, self.mode, self.mutable, self.loops, self.deferred = name, ty, mode, mutable, loops, False
        self.hidden = False  # a loop variable has its name
        self.handed = False  # a deferred call takes it at the end of the block


PLACES = 'own', 'ref', 'mut', 'view'  # what a `ref` argument may name
# What belongs to the function that is being written, and is set aside for the body of a closure.
CONTEXT = 'vars', 'ints', 'state', 'loops', 'halved', 'result', 'fallible', 'arena', 'tasks', 'types', 'leave', 'free'


class Generator:
    """Writes programs that are mostly right: it tracks what each path moved, and sometimes ignores that."""

    def __init__(self, seed):
        self.rng = r = random.Random(seed)
        # Its own numbers, so that the other seeds give the programs they gave before.
        self.records = RECORDS or random.Random(f'records {seed}').random() < 0.3
        self.names, self.ids, self.free = 0, 9, []
        self.reuse = r.random() < 0.4                 # names used again, also over an owner
        self.risk = r.choice((0, 0, 0.03, 0.1))        # chance to ignore the state of a value
        self.leaving = r.random() < 0.6               # moves in branches that leave
        self.arena, self.closures, self.views = r.random() < 0.3, r.random() < 0.5, r.random() < 0.5
        self.records = self.records and (self.views or RECORDS)
        self.views = self.views or self.records
        self.tasks, self.lists = not self.arena and r.random() < 0.3, r.random() < 0.3
        self.handing = random.Random(f'hand:{seed}').random() < 0.5  # of its own, so the other programs stay as they were
        self.given = []                               # what the deferred calls of this block take
        self.stale = 0.4 if self.views and r.random() < 0.3 else 0  # uses of a view after its owner moved or changed
        self.renews = 0.2 if r.random() < 0.4 else 0  # locals that get another value
        self.halves = r.random() < 0.2                # moves on the right of and, or and catch, and uses after them
        self.types = r.sample([ty for ty in OWNERS if self.arena or ty not in IN_ARENA], r.randint(3, 6))
        if 'M' in self.types and r.random() < 0.5:
            self.types.remove('M')
        if self.lists:
            self.types = [*{ty: 0 for ty in (*self.types, 'L', 'F')}]
        if self.halves or r.random() < 0.3:
            self.types = [ty for ty in self.types if ty in FLAT] or ['B', 'Q']
        self.program, self.roots = {}, {}             # roots: view -> what it looks into
        for number in range(r.choice((1, 1, 2, 2, 3))):
            self.function(f'f{number}')
        self.drive()

    def name(self, letter='x'):
        self.names += 1
        return f'{letter}{self.names}'

    def id(self):
        self.ids += 1
        return self.ids

    def chance(self, probability):
        return self.rng.random() < probability

    def function(self, name):
        r = self.rng
        self.vars, self.state, self.loops, self.ints, self.free = [], {}, [], [], []
        self.fallible = r.random() < (0.9 if self.tasks else 0.6)
        self.result = r.choice(('int', 'int', 'void', *self.types))
        self.halved = []                               # what only the right side of an operator moved
        parameters = [('s', 'Z', 'mut')] * self.arena
        for _ in range(r.choice((0, 1, 1, 2, 3))):
            mode = r.choice(('own', 'own', 'own', 'ref', 'mut'))
            ty = r.choice(self.types)
            if ty == 'C' and mode == 'mut':
                mode = 'ref'  # there is no `mut` parameter of a function type
            parameter = Var(self.name('p'), ty, mode, mode == 'mut', 0)
            parameters.append((parameter.name, ty, mode))
            self.vars.append(parameter)
            self.state[parameter.name] = 'live'
        self.budget = r.randint(6, 16)
        body = self.block(0, ('return', None))
        self.program[name] = parameters, self.result, self.fallible, body

    def drive(self):
        self.fallible, self.vars, self.state, self.loops, self.ints, self.halved = False, [], {}, [], [], []
        body = []
        for name, (parameters, result, fallible, _) in self.program.items():
            arguments, after = [('arg', 0)], []
            for _, ty, mode in parameters:
                if ty == 'Z':
                    arguments.append(('mut', 's'))
                elif mode == 'own' and not self.arena:
                    arguments.append(self.fresh(ty))
                else:
                    local = self.name('a')
                    body.append(('let', local, True, ty, self.fresh(ty)))
                    if mode == 'own':
                        arguments.append(('move', local))
                        continue
                    arguments.append((mode, local))
                    after.append(('do', ('call', 'eatM', (('move', local),))) if ty == 'M'
                                 else ('do', ('call', 'look' + ty, (('ref', local),))))
            body.append(('say', name, 0))
            call = 'call', name, tuple(arguments)
            if result == 'void':
                body.append(('caught', call, [('say', 'failed', 0)]) if fallible else ('do', call))
            elif result == 'int':
                body.append(('print', ('catch', call, ('int', -1)) if fallible else call))
            else:
                value = ('catch', call, self.fresh(result)) if fallible else call
                body.append(('do', ('call', 'eat' + result, (value,))))
            body += [*after, ('live',)]
        self.program['drive'] = [('s', 'Z', 'mut')] * self.arena, 'void', False, body

    # State

    def usable(self, types, move=False, mutable=False, modes=('own', 'ref', 'mut')):
        """Variables of these types that this place may use; sometimes one that it may not."""
        found = [v for v in self.vars if v.ty in types and v.mode in modes and (v.mutable or not mutable) and not v.hidden]
        if self.chance(self.risk):
            return [v for v in found if self.state[v.name] != 'live'] or found
        if move:
            return [v for v in found if v.mode == 'own' and self.state[v.name] == 'live' and self.may_move(v)]
        return [v for v in found if self.state[v.name] == 'live']

    def may_move(self, v):
        if v.deferred:
            return False
        if v.loops == len(self.loops):
            return True
        # From outside a loop only on a path that never comes back to this place.
        how, target = self.leave
        return self.leaving and (how in {'return', 'fail'} or how == 'break' and v.loops >= target
                                 or how == 'continue' and v.loops > target)

    leave = None, None

    def take(self, v):
        self.lose(v.name)
        self.state[v.name] = 'moved'
        return 'move', v.name

    def taken(self, ty):
        """A field moved out of a record that ends there: only as the whole value of let, mut or return."""
        found = [(v, field) for v in self.usable(FIELDS.keys() - {'D', 'F'}, move=True) for field, part in FIELDS[v.ty] if part == ty]
        if not found or self.chance(0.25):
            return None
        v, field = self.rng.choice(found)
        return 'taken', self.take(v)[1], v.ty, field

    def lose(self, name):
        """The views of this owner may not be used any more."""
        for view, root in self.roots.items():
            if root == name and view in self.state:
                self.state[view] = 'moved'
                self.lose(view)

    def lend(self, v):
        self.lose(v.name)
        return 'mut', v.name

    def one_side(self, before):
        """The right side of an operator is written: join it with the path that skips it."""
        self.halved += [v for v in self.vars if v.mode == 'own' and before[v.name] == 'live' != self.state[v.name]]
        self.state = self.join(before, self.state)

    def join(self, first, second):
        """States after two paths meet; None is a path that left."""
        if first is None or second is None:
            return dict(second if first is None else first)
        return {name: state if state == second.get(name) else 'maybe' for name, state in first.items()}

    # Expressions

    def fresh(self, ty):
        if ty in {'T', 'F', 'B', 'L', 'C'}:
            return 'new', 'A' if ty == 'B' and self.arena and self.chance(0.3) else ty, self.id()
        if ty in VARIANTS:
            variant = self.rng.choice(tuple(VARIANTS[ty])[1:] * 2 + tuple(VARIANTS[ty])[:1])
            return 'make', ty, variant, tuple(self.fresh(part) for _, part in VARIANTS[ty][variant])
        return 'make', ty, None, tuple(self.fresh(part) for _, part in FIELDS[ty])

    def owner(self, ty, depth=2):
        r = self.rng
        own = self.usable({ty}, move=True)
        if own and self.chance(0.6):
            return self.take(r.choice(own))
        if self.lists and ty == 'F' and depth > 0 and self.chance(0.25) and (lists := self.usable({'L'}, mutable=True)):
            _, name = self.lend(r.choice(lists))
            before = dict(self.state)
            fallback = self.owner('F', depth - 1)
            self.one_side(before)
            return 'pop', name, fallback
        kind = r.random()
        if depth <= 0 or kind < 0.3:
            return self.fresh(ty)
        if kind < 0.45:
            return 'call', 'pass' + ty, (self.owner(ty, depth - 1),)
        if kind < 0.7 and (call := self.call(ty, depth - 1)):
            return call
        if ty == 'C' and kind < 0.9 and self.arena:
            found = self.usable(set(READS) - {'M', *IN_ARENA}, move=True)
            if found:
                taken = r.sample(found, min(len(found), r.randint(1, 3)))
                return 'closure', tuple([self.take(v) for v in taken]), tuple(v.ty for v in taken)
        if kind < 0.8 and ty not in {'M', *IN_ARENA}:
            choice = r.random()
            if self.closures and choice < 0.5:
                return self.literal(ty, depth)
            if ty in {'F', 'B'} and choice < 0.75:
                return 'call', 'first' + ty, (self.owner('G' if ty == 'F' else 'V', depth - 1),)
            if ty == 'F' and choice < 0.9:
                return 'call', 'unwrapF', (self.owner('O', depth - 1), self.owner('F', depth - 1))
            if ty in {'G', 'V'} and choice < 0.75:
                return 'call', 'flip' + 'FB'[ty == 'V'], (self.owner(ty, depth - 1),)
            return 'call', 'pick' + ty, (('arg', r.randrange(2)), self.owner(ty, depth - 1), self.owner(ty, depth - 1))
        if ty in VARIANTS:
            variant = r.choice(tuple(VARIANTS[ty])[1:])
            return 'make', ty, variant, tuple([self.owner(part, depth - 1) for _, part in VARIANTS[ty][variant]])
        if ty in FIELDS:
            return 'make', ty, None, tuple([self.owner(part, depth - 1) for _, part in FIELDS[ty]])
        return self.fresh(ty)

    def literal(self, result, depth):
        """A call of once, twice, maybe or attempt with a closure literal, whose body is a block like any other."""
        r = self.rng
        captures, inner = [], []
        # A view cannot be captured: the compiler refuses it with E103 'Expected ref F, found F' (2026-12-24).
        found = self.usable([ty for ty in self.types if ty not in IN_ARENA])
        for v in r.sample(found, min(len(found), r.randint(0, 3))):
            how = 'mut' if v.mutable and (v.ty in REPLACE or v.ty == 'L') and self.chance(0.6) else 'ref'
            captures.append(self.lend(v) if how == 'mut' else (how, v.name))
            inner.append(Var(v.name, v.ty, how, how == 'mut', 0))
        ints = r.sample(self.ints, min(len(self.ints), r.randint(0, 1)))
        captures += [('copy', name) for name in ints]
        callee = r.choice(('once', 'twice', 'maybe', 'attempt'))
        arguments = [('arg', r.choice((0, 0, 1, 2)))]
        if callee == 'maybe':
            arguments.append(self.owner(result, depth - 1) if result != 'int' else self.integer(depth - 1))
        outer = {name: getattr(self, name) for name in CONTEXT}
        self.free = list(self.free)
        self.vars, self.ints, self.state, self.loops, self.halved = [], ints, {}, [], []
        self.result, self.fallible, self.arena, self.tasks = result, callee == 'attempt', False, False
        self.types = [ty for ty in self.types if ty not in IN_ARENA] or ['F', 'B']
        body, _ = self.nested(2, ('return', None), inner)
        for name, value in outer.items():
            setattr(self, name, value)
        call = 'with', callee, result, tuple(captures), body, tuple(arguments)
        if callee != 'attempt':
            return call
        if self.fallible and self.chance(0.5):
            return 'try', call
        before = dict(self.state)
        fallback = self.owner(result, depth - 1) if result != 'int' else self.integer(depth - 1)
        self.one_side(before)
        return 'catch', call, fallback

    def raw_call(self, result, depth):
        """(call, fallible) of an earlier function with this result, or None."""
        names = [name for name, function in self.program.items() if function[1] == result]
        if not names:
            return None
        name = self.rng.choice(names)
        parameters, _, fallible, _ = self.program[name]
        arena = [('mut', 's')] * bool(parameters and parameters[0][1] == 'Z')
        if arena and not self.arena:
            return None  # inside a closure, which has not captured it
        parameters = parameters[len(arena):]
        lent = {}
        for _, ty, mode in parameters:  # lent locals must exist, and be apart from each other
            if mode != 'own':
                found = [v for v in self.usable({ty}, mutable=mode == 'mut') if v.name not in lent.values()]
                if not found:
                    return None
                v = self.rng.choice(found)
                if mode == 'mut':
                    self.lend(v)
                lent[len(lent)] = v.name
        lent = iter(lent.values())
        arguments = [('arg', self.rng.choice((0, 0, 0, 1, 2, 5))), *arena]
        outer, self.arena = self.arena, self.arena and not arena  # one argument is s: the others cannot use it
        for _, ty, mode in parameters:
            if mode != 'own':
                arguments.append((mode, next(lent)))
            elif ty in IN_ARENA and arena:
                found = self.usable({ty}, move=True)
                if not found:
                    break
                arguments.append(self.take(self.rng.choice(found)))
            else:
                arguments.append(self.owner(ty, depth))
        self.arena = outer
        if len(arguments) <= len(parameters) + len(arena):
            return None
        return ('call', name, tuple(arguments)), fallible

    def call(self, result, depth):
        found = self.raw_call(result, depth)
        if found is None:
            return None
        call, fallible = found
        if not fallible:
            return call
        if self.fallible and self.chance(0.6):
            return 'try', call
        before = dict(self.state)
        fallback = self.integer(depth - 1) if result == 'int' else self.owner(result, depth - 1)
        self.one_side(before)
        return 'catch', call, fallback

    def integer(self, depth=2):
        r, kind = self.rng, self.rng.random()
        if depth > 0:
            if kind < 0.2:
                ty = r.choice(self.types)
                return 'call', 'eat' + ty, (self.owner(ty, depth - 1),)
            if kind < 0.3:
                return 'call', 'add', (self.integer(depth - 1), self.integer(depth - 1))
            if kind < 0.45 and (call := self.call('int', depth - 1)):
                return call
            if kind < 0.52:
                ty = r.choice([ty for ty in self.types if ty in {'T', 'F', 'B'}] or ['F'])
                value = self.owner(ty, depth - 1)
                return 'temp', ty, ('call', 'pass' + ty, (value,)) if value[0] == 'move' else value
            if kind < 0.56 and self.closures:
                return self.literal('int', depth)
        if kind < 0.9 and (found := self.usable(OWNERS if self.views else self.types, modes=(*PLACES, 'slice'))):
            views = [v for v in found if v.mode in {'view', 'slice'}]
            v = r.choice(views if views and self.chance(0.5) else found)
            if v.mode == 'slice':
                return 'read', v.name, v.ty
            if v.ty in VARIANTS or self.chance(0.3):
                return 'call', 'look' + v.ty, (('ref', v.name),)
            return ('data', v.name) if v.ty == 'F' and self.chance(0.5) else ('read', v.name, v.ty)
        if self.ints and self.chance(0.5):
            return 'var', r.choice(self.ints)
        return r.choice((('int', self.id()), ('arg', r.randrange(3))))

    def condition(self, depth=2):
        r, kind = self.rng, self.rng.random()
        if self.halves and depth > 0 and kind < 0.7 and (own := self.usable(set(OWNERS) - {'M'}, move=True)):
            before, v = dict(self.state), r.choice(own)
            right = 'over', ('call', 'eat' + v.ty, (self.take(v),)), r.choice((0, 0, 9))
            self.one_side(before)
            return r.choice(('and', 'or')), self.condition(0), right
        if depth <= 0 or kind < 0.55:
            if self.loops and self.chance(0.4):
                return 'is', r.choice(self.loops)[1], r.randint(0, 2)
            return 'bit', r.randrange(4)
        if kind < 0.7:
            return 'over', self.integer(1), r.choice((0, 5, 20))
        if kind < 0.75:
            return 'not', self.condition(depth - 1)
        left = self.condition(depth - 1)
        before = dict(self.state)
        # Often a move that only one of the two paths runs.
        right = ('over', self.integer(1), 0) if self.chance(0.6) else self.condition(depth - 1)
        self.one_side(before)
        return r.choice(('and', 'or')), left, right

    # Statements

    def exit_kind(self):
        """(how, index of the loop it goes to)."""
        r = self.rng
        kinds = ['return'] * 2 + ['fail'] * self.fallible + ['break', 'break', 'continue'] * bool(self.loops)
        how = r.choice(kinds)
        if how in {'return', 'fail'}:
            return how, None
        target = len(self.loops) - 1
        while target and self.loops[target - 1][0] and self.chance(0.4):
            target -= 1
        return how, target

    def leave_by(self, leave, scope):
        """The statements that leave: an M that would end here is consumed first."""
        how, target = leave
        body = []
        if how != 'fail':
            first = 0 if how == 'return' else None
            for v in list(self.vars):
                inside = v.loops > target if first is None else True
                if v.ty == 'M' and inside and not v.handed and self.state[v.name] == 'live' and v.mode == 'own' and not self.chance(self.risk):
                    body.append(('do', ('call', 'eatM', (self.take(v),))))
        if how == 'return':
            if self.result == 'void':
                value = None
            else:
                value = self.integer(1) if self.result == 'int' else self.taken(self.result) or self.owner(self.result, 1)
            body.append(('return', value))
        elif how == 'fail':
            body.append(('fail',))
        else:
            label, _, broken = self.loops[target]
            if how == 'break':
                broken.append(dict(self.state))
            body.append((how, label if target < len(self.loops) - 1 or label and self.chance(0.3) else None))
        return body

    def nested(self, depth, leave=None, bound=()):
        """A block with its own names. Returns it and the state at its end, None when it leaves."""
        outer, before = self.leave, len(self.vars)
        if leave:
            self.leave = leave
        self.vars += bound
        for v in bound:
            self.state[v.name] = 'live'
        body = self.block(depth, leave)
        self.leave = outer
        self.close(before)
        after = None if diverges(body) else self.state
        return body, after

    def close(self, before):
        for v in self.vars[before:]:
            self.state.pop(v.name, None)
            if '.' not in v.name:  # the field of a record is no name for a local
                self.free.append(v.name.split("'")[0])
        del self.vars[before:]

    def block(self, depth, leave):
        """The statements of one block; leave says how it must end, None when it falls through."""
        before = len(self.vars)
        ints = len(self.ints)
        outer, self.given = self.given, []
        if leave and depth == 0:
            self.leave = leave
        body = []
        for _ in range(self.rng.randint(1, 3) if depth else 40):
            if self.budget <= 0:
                break
            self.budget -= 1
            body += self.statement(depth)
            if diverges(body):
                break
        if not diverges(body):
            if self.chance(0.3) and (found := self.usable(self.types)):
                v = self.rng.choice(found)
                body.append(('do', ('call', 'look' + v.ty, (('ref', v.name),))))
            if leave:
                body += self.leave_by(leave, before)
            else:
                for v in self.vars[before:]:
                    if v.ty == 'M' and v.mode == 'own' and not v.handed and self.state[v.name] == 'live' and not self.chance(self.risk):
                        body.append(('do', ('call', 'eatM', (self.take(v),))))
        del self.ints[ints:]
        for v in self.given:
            v.handed = v.deferred = False
            if v.name in self.state:
                self.take(v)
        self.given = outer
        if depth:
            self.close(before)
        return body

    def bind(self, ty, mutable):
        name = self.name()
        if self.reuse and self.free and self.chance(0.4):
            name = f"{self.free.pop(self.rng.randrange(len(self.free)))}'{self.names}"
        v = Var(name, ty, 'own', mutable, len(self.loops))
        self.vars.append(v)
        self.state[v.name] = 'live'
        return v.name

    def statement(self, depth):
        r, kind = self.rng, self.rng.random()
        ty = r.choice(self.types)
        if self.chance(self.renews) and (renewed := self.renew()):
            return renewed
        if self.halves and self.chance(0.4):  # often wrong: it was moved if the right side ran
            found = [v for v in self.halved if self.state.get(v.name) == 'maybe' and v.ty in READS and not v.hidden]
            if found:
                v = r.choice(found)
                return [('print', ('read', v.name, v.ty))]
        if kind < 0.24:
            value, mutable = self.taken(ty) or self.owner(ty), self.chance(0.8 if self.renews else 0.4)
            made = [('let', self.bind(ty, mutable), mutable, ty, value)]
            return made + self.hand() if self.handing and not self.arena and self.chance(0.4) else made
        if kind < 0.32:
            return [('print', self.integer())]
        if kind < 0.35:
            return [('live',)]
        if kind < 0.38:
            value, name = self.integer(), self.name('k')
            self.ints.append(name)
            return [('let', name, False, 'int', value)]
        if kind < 0.42:
            value = self.owner(ty) if ty != 'M' else self.integer()
            # The interpreter releases a Buffer of a bare `move x` only at the end of the block, compiled
            # code at once (found 2026-12-24, at b08afc06; only live_allocations() shows it).
            if value[0] == 'temp':
                return [('print', value)]  # its text may start with a parenthesis
            return [('do', ('call', 'pass' + ty, (value,)) if value[0] == 'move' else value)]
        if kind < 0.49:
            return self.defer()
        if kind < 0.55:
            return self.replace()
        if kind < 0.59:
            return self.split()
        if self.tasks and self.fallible and self.chance(0.25):
            return self.scope()
        if kind < 0.61 and (lists := self.usable({'L'}, mutable=True)):
            _, name = self.lend(r.choice(lists))
            return [('push', name, self.owner('F', 1))]
        if self.lists and depth < 3 and self.chance(0.25):
            return self.element(depth)
        if kind < 0.72 and self.views and (made := self.view()):
            return made
        if kind < 0.69:
            return self.handled(depth)
        if depth >= 3:
            return [('print', self.integer(1))]
        if kind < 0.84:
            return self.branch(depth)
        if kind < 0.90:
            return self.matching(depth)
        return self.repeat(depth)

    def look_into(self, v, how, ty, mode='view', field=''):
        made = Var(self.name('w') + field, ty, mode, False, len(self.loops))
        self.vars.append(made)
        self.state[made.name], self.roots[made.name] = 'live', v.name
        node = 'view', made.name, ('part', v.name, how)
        if self.chance(self.stale) and ty in READS and self.state[v.name] == 'live':
            if v.mutable and v.ty == 'L':
                change = 'push', self.lend(v)[1], self.fresh('F')
            elif v.mutable and v.ty in REPLACE:
                change = 'do', ('call', 'poke' + v.ty, (self.lend(v),))
            elif v.mode == 'own' and self.may_move(v):
                change = 'do', ('call', 'eat' + v.ty, (self.take(v),))
            else:
                return [node]
            return [node, change, ('print', ('read', made.name, ty))]
        return [node]

    def view(self):
        """A local that looks into an owner: a reference to a field, or a slice of a Buffer."""
        if self.records and self.chance(0.9 if RECORDS else 0.6) and (made := self.keep()):
            return made
        found = self.usable({'F', 'B', *FIELDS}, modes=PLACES)
        if not found:
            return []
        v = self.rng.choice(found)
        if v.ty in {'F', 'B'}:
            return self.look_into(v, '.data' if v.ty == 'F' else '', 'B', 'slice')
        field, ty = self.rng.choice([field for field in FIELDS[v.ty] if field[1] != 'C'])
        return self.look_into(v, f'part{v.ty}_{field}', ty)

    def keep(self):
        """A local record with a reference field. The variable is its field, as in w3.item, and it is a view of
        what the field refers to: the owner must stay as it is while the record is used."""
        r = self.rng
        found = self.usable(set(KEPT) | set(FIELDS), modes=PLACES)
        if not found:
            return []
        v = r.choice(found)
        fields = [field for field in FIELDS.get(v.ty, ()) if field[1] in KEPT]
        field, ty = r.choice(fields) if fields and (v.ty not in KEPT or self.chance(0.4)) else ('', v.ty)
        form = r.choice(('literal', 'literal', 'call', 'wrap'))
        return self.look_into(v, f'keep:{form}:{ty}:{field}', ty, field='.k.item' if form == 'wrap' else '.item')

    def element(self, depth):
        """if l.len > 0 { a step with an element }"""
        r, kind = self.rng, self.rng.random()
        made = []
        if not (found := self.usable({'L'}, mutable=self.chance(0.8))):
            value = self.fresh('L')
            made = [('let', self.bind('L', True), True, 'L', value)]
            found = self.vars[-1:]
        v = r.choice(found)
        before, count = dict(self.state), len(self.vars)
        if not v.mutable or kind < 0.25:
            first = self.look_into(v, 'atL', 'F')
        else:
            _, name = self.lend(v)
            at, use = r.choice(('first', 'last')), r.random()
            step = ('swap_remove', name, at) if kind < 0.6 else ('replace', name, at, self.owner('F', 1))
            into = self.usable({'P', 'G', 'D'}, mutable=True)
            if use < 0.5:
                first = [('let', self.bind('F', False), False, 'F', step)]
            elif use < 0.65 and into:
                target = r.choice(into)
                self.lose(target.name)
                first = [('set', target.name, 'a' if target.ty == 'D' else 'b', step)]
            else:
                first = [('do', step if use < 0.85 else ('call', 'eatF', (step,)))]
        body, after = self.nested(depth + 1, self.exit_kind() if self.chance(0.2) else None)
        self.close(count)
        other = []
        if after is not None:
            self.balance(other, before, after)
        self.state = self.join(after, before)
        return [*made, ('if', ('some', v.name), first + body, other)]

    def hand(self):
        """defer endX(move x): x stays usable until its block ends."""
        found = [v for v in self.usable(self.types, move=True) if v.loops == len(self.loops) or self.chance(self.risk)]
        if not found:
            return []
        v = self.rng.choice(found)
        v.handed = v.deferred = True
        self.given.append(v)
        return [('defer', ('call', 'end' + v.ty, (('move', v.name),)))]

    def defer(self):
        if self.handing and self.chance(0.1 if self.arena else 0.7) and (made := self.hand()):
            return made
        found = self.usable(self.types, modes=PLACES)
        if not found or self.chance(0.9 if self.arena else 0.2):  # none on what may be in the arena (E172)
            return [('defer', ('call', 'note', (('int', self.id()),)))]
        v = self.rng.choice(found)
        v.deferred = True
        if v.mutable and v.ty in REPLACE and self.chance(0.4):
            return [('defer', ('call', 'poke' + v.ty, (self.lend(v),)))]
        return [('defer', ('call', 'note' + v.ty, (('ref', v.name),)))]

    def replace(self):
        r = self.rng
        found = self.usable([ty for ty in self.types if ty in REPLACE], mutable=True)
        if not found:
            return [('print', self.integer())]
        v = r.choice(found)
        if self.chance(0.3):
            return [('do', ('call', 'poke' + v.ty, (self.lend(v),)))]
        if v.ty in {'G', 'V'} and self.chance(0.3):
            part = 'FB'[v.ty == 'V']
            return [('do', ('call', 'put' + part, (self.lend(v), self.owner(part))))]
        field = r.choice([field for field in REPLACE[v.ty] if field != 'f' or self.arena])
        self.lose(v.name)
        return [('set', v.name, field, self.owner('B' if v.ty == 'F' else dict(FIELDS[v.ty])[field]))]

    def renew(self):
        """Another value for a mut local, often one that was moved; the value may take the old one: x = passF(move x)."""
        found = [v for v in self.vars if v.ty in self.types and v.mode == 'own' and v.mutable and not v.hidden
                 and (v.ty != 'M' or self.state[v.name] == 'moved' or self.chance(self.risk))
                 and (not v.handed or self.chance(self.risk))]  # E160: a deferred call takes the value it has
        if not found:
            return None
        v = self.rng.choice([v for v in found if self.state[v.name] != 'live'] * self.chance(0.5) or found)
        value = self.owner(v.ty, 1)
        self.lose(v.name)
        self.state[v.name] = 'live'
        return [('assign', v.name, value)]

    def split(self):
        ty = self.rng.choice([ty for ty in self.types if ty in {'P', 'R', 'M', 'G', 'V', 'H'}] or ['P'])
        value = self.owner(ty, 1)
        return [('split', ty, tuple(self.bind(part, False) for _, part in FIELDS[ty]), value)]

    def handled(self, depth):
        """A failing call with a handler that leaves, or one on E!void that may fall through."""
        r = self.rng
        names = [name for name, function in self.program.items() if function[2]]
        if not names:
            return [('print', self.integer())]
        result = self.program[r.choice(names)][1]
        found = self.raw_call(result, 1)
        if found is None or not found[1]:
            return [('do', found[0])] if found and result == 'void' else [('print', self.integer(0))]
        before = dict(self.state)
        if result == 'void':
            if self.fallible and self.chance(0.3):
                return [('do', ('try', found[0]))]
            body, after = self.nested(depth + 1, self.exit_kind() if self.chance(0.4) else None)
            self.state = self.join(after, before)
            return [('caught', found[0], body)]
        body, _ = self.nested(depth + 1, self.exit_kind())
        self.state = before
        mutable = self.chance(0.3)
        if result == 'int':
            name, mutable = self.name('k'), False
            self.ints.append(name)
        else:
            name = self.bind(result, mutable)
        return [('handler', name, mutable, result, found[0], self.chance(0.7), body)]

    def balance(self, body, state, other):
        """Move what the other path moved too, so that both agree where the paths meet."""
        for v in self.vars:
            if v.mode == 'own' and v.ty not in FLAT and state[v.name] == 'live' and other[v.name] != 'live' and not self.chance(max(self.risk, 0.04)):
                body.append(('do', ('call', 'eat' + v.ty, (('move', v.name),))))
                state[v.name] = 'moved'

    def branch(self, depth):
        condition = self.condition()
        before = dict(self.state)
        body, yes = self.nested(depth + 1, self.exit_kind() if self.chance(0.4) else None)
        self.state = dict(before)
        other, no = self.nested(depth + 1, self.exit_kind() if self.chance(0.12) else None) if self.chance(0.4) else ([], self.state)
        if yes is not None and no is not None:
            self.balance(body, yes, no)
            self.balance(other, no, yes)
        self.state = self.join(yes, no) if yes is not None or no is not None else before
        return [('if', condition, body, other)]

    def scope(self):
        """A task scope: two to four spawns, then joins and uses of their results."""
        r = self.rng
        body, handles, lent, count = [], [], {}, len(self.vars)
        for _ in range(r.randint(2, 4)):
            result = r.choice(('int', 'int', 'void', r.choice([ty for ty in self.types if ty != 'M'] or ['F'])))
            found = self.raw_call(result, 1) if self.chance(0.5) else None
            if found:
                call = found[0]
            elif result in OWNERS:
                call = 'call', 'pass' + result, (self.owner(result, 1),)
            else:
                ty = r.choice(self.types)
                own = self.usable({ty}) if self.chance(0.5) else []
                result = 'int'
                if own:
                    call = 'call', 'look' + ty, (('ref', r.choice(own).name),)
                elif ty != 'M' and self.chance(0.7):
                    call = 'call', 'test' + ty, (('arg', r.randrange(3)), self.owner(ty, 1))
                else:
                    call = 'call', 'eat' + ty, (self.owner(ty, 1),)
            for argument in call[2]:
                if argument[0] in {'ref', 'mut'} and argument[1] in self.state:  # lent until the join
                    lent.setdefault(argument[1], self.state[argument[1]])
                    self.state[argument[1]] = 'lent'
            handle = self.name('h')
            handles.append((handle, result))
            body.append(('spawn', handle, call))
        for handle, result in r.sample(handles, len(handles)):
            if result in OWNERS:  # SPEC.md does not say when a result that nobody joins ends
                body.append(('let', self.bind(result, False), False, result, ('join', handle)))
            elif result == 'int' and self.chance(0.4):
                body.append(('print', ('join', handle)))
            if self.chance(0.3):
                body.append(('print', self.integer(1)))
        self.close(count)
        for name, state in lent.items():
            self.state[name] = state
        return [('tasks', body)]

    def matching(self, depth):
        r = self.rng
        ty = r.choice([ty for ty in self.types if ty in VARIANTS] or ['S'])
        borrowed = self.usable({ty}) if self.chance(0.35) else None
        scrutinee = ('ref', r.choice(borrowed).name) if borrowed else self.owner(ty, 1)
        variants = list(VARIANTS[ty])
        taking = bool(borrowed) or self.chance(0.9)
        if self.chance(0.3):
            variants = r.sample(variants, r.randint(1, len(variants) - 1)) + ['_']
        if len(variants) > 2 and self.chance(0.6):  # one arm for several variants, each of them named
            shared = tuple(r.sample([v for v in variants if v != '_'], r.randint(2, len(variants) - 1)))
            variants = [shared, *[v for v in variants if v not in shared]]
        before, arms, ends = dict(self.state), [], []
        for variant in variants:
            several = isinstance(variant, tuple)
            if several:
                parts = [[part for _, part in VARIANTS[ty][one]] for one in variant]
                fields = [(None, part) for part in OWNERS for _ in range(min(have.count(part) for have in parts))]
            else:
                fields = VARIANTS[ty].get(variant, ())
            bound = [Var(self.name('v'), part, 'ref' if borrowed else 'own', False, len(self.loops))
                     if taking and self.chance(0.75) else None for _, part in fields]
            self.state = dict(before)
            body, after = self.nested(depth + 1, self.exit_kind() if self.chance(0.25) else None, [v for v in bound if v])
            names = tuple(v and v.name for v in bound)
            if several:  # the same names in each pattern, at any field of their type
                patterns = []
                for have in parts:
                    places = [None] * len(have)
                    for v in filter(None, bound):
                        places[r.choice([at for at, part in enumerate(have) if part == v.ty and not places[at]])] = v.name
                    patterns.append(tuple(places))
                names = tuple(patterns)
            arms.append((variant, names, body))
            if after is not None:
                ends.append((body, after))
        for body, after in ends:
            for _, other in ends:
                self.balance(body, after, other)
        self.state = before
        for number, (_, after) in enumerate(ends):
            self.state = self.join(self.state, after) if number else after
        return [('match', 'ref' if borrowed else 'own', scrutinee, arms, ty)]

    def repeat(self, depth):
        r = self.rng
        kind = r.choice(('while', 'while', 'for', 'loop'))
        label, index, count = self.name('l') if self.chance(0.5) else None, self.name('c'), r.randint(1, 3)
        hidden = [v for v in self.vars if v.ty != 'M' and not v.hidden and '.' not in v.name]  # the field of a record is no name
        if kind == 'for' and self.reuse and hidden and self.chance(0.6):
            gone = [v for v in hidden if self.state[v.name] != 'live']
            over = r.choice(gone or hidden)
            over.hidden, index = True, f"{over.name.split(chr(39))[0]}'{self.names}"
        else:
            over = None
        before = dict(self.state)
        self.loops.append((label, index, broken := []))
        outer, self.leave = self.leave, (None, None)
        condition = 'less', index, count
        if kind == 'while' and self.chance(0.3):
            condition = 'and', condition, self.condition(1)
            self.one_side(before)
        entry = dict(self.state)
        leave = None
        if kind == 'loop':
            leave = self.exit_kind()
            while leave[0] == 'continue':
                leave = self.exit_kind()
        body, _ = self.nested(depth + 1, leave)
        self.loops.pop()
        if over:
            over.hidden = False
        self.leave = outer
        self.state = entry
        for number, state in enumerate(broken):
            state = {name: state[name] for name in entry}
            self.state = state if kind == 'loop' and not number else self.join(self.state, state)
        return [(kind, label, index, count, body, condition)]


RECORDS = False  # --records: every program has records with a reference field


def generate(seed):
    return Generator(seed).program


def generic_record_pairs():
    """Generate pairs independently of the random seed stream. Swap the last read and the owner operation."""
    for owner in ('P', 'R'):
        fields = FIELDS[owner]
        parts = tuple(('new', ty, i) for i, (_, ty) in enumerate(fields, 1))
        make = ('let', 'x1', True, owner, ('make', owner, None, parts))
        for field, ty in (('', owner), fields[0]):
            for form in ('generic', 'held', 'heldBuffer'):
                if form == 'heldBuffer' and ty != 'B':
                    continue
                view = ('view', 'w1.item', ('part', 'x1', f'keep:{form}:{ty}:{field}'))
                read = ('print', ('read', 'w1.item', ty))
                move = ('do', ('call', 'eat' + owner, (('move', 'x1'),)))
                change = ('set', 'x1', 'a', ('new', fields[0][1], 3))
                for step in (move, change):
                    right = {'drive': ([], 'void', False, [make, view, read, step])}
                    wrong = {'drive': ([], 'void', False, [make, view, step, read])}
                    yield right, wrong


# Running ----------------------------------------------------------------------------------------------------------

EXPECTED = {'E112', 'E160', 'E172', 'E331', 'E332', 'E715', 'E754'}  # what a refusal about ownership may say
SANITIZE = ('-std=c11', '-O0', '-g1', '-w', '-fsanitize=address,undefined', '-fno-sanitize-recover=all')
BATCH = 12


def check(text, work):
    """(code, message, checked program): code is 'ok', an E-code, or 'crash' when the compiler itself fails."""
    from crank_lang.frontend.frontend import Fault
    from crank_lang.ir.ir_verify import IRInvariantError
    from crank_lang.ir.pass_verify import verification
    from tools.checks.conformance import checked
    path = Path(work) / 'main.crk'
    path.write_text(text, encoding='utf-8')
    try:
        with verification('native'):  # the independent replay of moves in the IR runs too
            return 'ok', '', checked(path)
    except IRInvariantError as error:
        return 'crash', str(error), None
    except Fault as fault:
        return fault.diagnostic.code, fault.diagnostic.message, None
    except Exception as error:
        return 'crash', f'{type(error).__name__}: {error}', None


def run_interpreter(typed, work):
    from tools.checks.fuzz_differential import interpret
    result = interpret(typed, steps=5_000_000)
    return result['output'].decode() if result['status'] == 'exit:0' else f"{result['status']}\n{result['output'].decode()}"


def run_native(typed, work):
    """Output of a build with AddressSanitizer, LeakSanitizer and UBSan, or its report."""
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.backends.c.native_build import host_target
    target, program = host_target(), Path(work) / 'program'
    program.with_suffix('.c').write_text(CBackend(typed).generate()[0])
    subprocess.run(['clang', *SANITIZE, *target.link_options(), *target.math_library(), '-o', program, program.with_suffix('.c')],
                   check=True, capture_output=True, timeout=300)
    run = subprocess.run([program], capture_output=True, timeout=120,
                         env={**os.environ, 'ASAN_OPTIONS': f'detect_leaks={int(sys.platform == "linux")}'})
    if run.returncode or run.stderr:
        report = re.search(r'(?:ERROR|SUMMARY|runtime error).*', run.stderr.decode(errors='replace'))
        return f'exit {run.returncode}: {report[0] if report else "stopped by a trap"}\n{run.stdout.decode()}'
    return run.stdout.decode()


def run_release(typed, work):
    from crank_lang.backends.c.backend import build
    from crank_lang.backends.c.native_build import host_target
    build(typed, Path(work) / 'release', target='native', optimize=True)
    run = subprocess.run([Path(work) / 'release' / host_target().program_name], capture_output=True, timeout=120)
    return f'exit {run.returncode}\n' * bool(run.returncode) + run.stdout.decode()


def run_clang_wasm(typed, work):
    from crank_lang.backends.c.backend import build
    build(typed, Path(work) / 'wasm', target='wasm', optimize=True)  # a debug build has frames that fill its stack
    return run_module(Path(work) / 'wasm', work)


def run_direct_wasm(typed, work):
    from crank_lang.backends.direct_wasm.direct_wasm import build
    build(typed, Path(work) / 'direct')
    return run_module(Path(work) / 'direct', work)


def run_module(directory, work):
    from tools.checks.fuzz_differential import NODE_RUNNER
    runner = Path(work) / 'runner.mjs'
    runner.write_text(NODE_RUNNER, encoding='utf-8')
    run = subprocess.run(['node', runner, (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), directory],
                         input=b'', check=True, capture_output=True, timeout=120)
    result, = json.loads(run.stdout)
    text = base64.b64decode(result['output']).decode()
    return text if result['status'] == 'exit:0' else f"{result['status']}\n{text}"


BACKENDS = {'interpreter': run_interpreter, 'native': run_native, 'release': run_release,
            'clang-wasm': run_clang_wasm, 'direct-wasm': run_direct_wasm}
SHARED = 'direct-wasm', 'clang-wasm', 'release'  # each runs a third of the seeds


def attempt(backend, typed, work):
    try:
        return BACKENDS[backend](typed, work)
    except subprocess.CalledProcessError as error:
        return f'{Path(str(error.cmd[0])).name} failed: {error.stderr.decode(errors="replace")[:600]}'
    except Exception as error:
        return f'{type(error).__name__}: {error}'


def kind_of(output, expected):
    """How an output differs: sorted lines tell a missing or repeated cleanup from a wrong order."""
    first = output.split('\n', 1)[0]
    if first.startswith('exit ') or 'failed: ' in first or first == 'trap':
        return re.sub(r'0x[0-9a-f]+|\d+', 'N', first)[:90]
    got, wanted = (collections.Counter(line for line in text.splitlines() if line[:1] == '~') for text in (output, expected))
    return ('cleanup runs twice' if got - wanted and not wanted - got else 'cleanup is missing' if wanted - got and not got - wanted
            else 'other order or output' if got == wanted else 'other cleanups')


def examine(program, work, backends, numbers=NUMBERS, prefix=''):
    """The finding of one program as (kind, detail), or None."""
    verdict, model = judge(program, numbers)
    if verdict == 'endless':
        return None
    code, message, typed = check(source({prefix: program}, numbers), work)
    if code == 'crash':
        return 'compiler crash', message
    if code != 'ok':
        return None if code in EXPECTED else ('unexpected ' + code, message)
    if verdict == 'wrong':
        return 'wrong program accepted', model
    for backend in backends:
        output = attempt(backend, typed, work)
        if output != model:
            return f'{backend}: {kind_of(output, model)}', difference(output, model)
    return None


def difference(output, model):
    got, wanted = output.splitlines(), model.splitlines()
    at = next((i for i, pair in enumerate(zip(got, wanted)) if pair[0] != pair[1]), min(len(got), len(wanted)))
    return f'line {at + 1}: got {got[at:at + 4]}, the model says {wanted[at:at + 4]}'


def run_group(seeds, backends, few=BATCH):
    """Check each seed, then run the accepted ones as one program per backend."""
    counts, findings, right = collections.Counter(), [], {}
    outcomes = {}
    with tempfile.TemporaryDirectory(prefix='ownership-') as work:
        for seed in seeds:
            program = generate(seed)
            verdict, model = judge(program)
            code, message, typed = check(source({'': program}), work)
            counts[f'{verdict} {"accepted" if code == "ok" else "refused " + code}'] += 1
            outcomes[seed] = verdict, code
            if code == 'crash' or code != 'ok' and code not in EXPECTED:
                findings.append((seed, 'compiler crash' if code == 'crash' else 'unexpected ' + code, message))
            elif code == 'ok' and verdict == 'wrong':
                findings.append((seed, 'wrong program accepted', model))
            elif code == 'ok' and verdict == 'right':
                output = attempt('interpreter', typed, work)
                if output != model:
                    findings.append((seed, 'interpreter: ' + kind_of(output, model), difference(output, model)))
                right[seed] = program, model
        if right:
            for backend in backends:
                if backend in SHARED:
                    right = dict(list(right.items())[:few])
                if backend == backends[0] or len(right) == few:
                    together = source({f's{seed}_': program for seed, (program, _) in right.items()})
                    code, message, typed = check(together, work)
                    wanted = ''.join(model for _, model in right.values())
                counts['run on ' + backend] += len(right)
                if code == 'ok' and attempt(backend, typed, work) == wanted:
                    continue
                found = [(seed, *finding) for seed, (program, _) in right.items() if (finding := examine(program, work, [backend]))]
                findings += found or [(min(right), backend + ': only as a group', f'{code} {message} seeds {sorted(right)}')]
    return counts, findings, outcomes


# Shrinking --------------------------------------------------------------------------------------------------------

def smaller(node):
    """Trees with one step removed: a statement, a block around statements, or part of an expression."""
    if isinstance(node, list):  # a block
        for index, child in enumerate(node):
            rest = node[:index], node[index + 1:]
            yield rest[0] + rest[1]
            for body in blocks(child):
                if body:
                    yield rest[0] + body + rest[1]
            for other in smaller(child):
                yield [*rest[0], other, *rest[1]]
        return
    if not isinstance(node, tuple) or not node:
        return
    kind = node[0]
    if kind == 'call' and node[1].startswith('pass') or kind in {'try', 'not'}:
        yield node[2][0] if kind == 'call' else node[1]
    elif kind in {'and', 'or'}:
        yield node[1]
        yield node[2]
    if kind in {'call', 'catch', 'temp', 'read', 'data', 'arg', 'var'}:
        yield 'int', 1
    if kind in {'call', 'make', 'catch', 'try'}:
        for ty in 'TFB':
            yield 'new', ty, 1
    for index, part in enumerate(node):
        if isinstance(part, (list, tuple)):
            for other in smaller(part):
                yield *node[:index], other, *node[index + 1:]


def without_parameter(program, name, index):
    """program with one parameter of a function gone, in its calls as well."""
    def calls(node):
        if isinstance(node, list):
            return [calls(part) for part in node]
        if not isinstance(node, tuple):
            return node
        if node[:2] == ('call', name):
            node = 'call', name, node[2][:index + 1] + node[2][index + 2:]
        return tuple(calls(part) for part in node)

    changed = {key: (parameters, result, fallible, calls(body)) for key, (parameters, result, fallible, body) in program.items()}
    parameters, *rest = changed[name]
    changed[name] = (parameters[:index] + parameters[index + 1:], *rest)
    return changed


def shrink(program, finding, backends, seconds=120):
    """(smaller program, numbers) with the same kind of finding."""
    end, numbers = time.monotonic() + seconds, tuple(NUMBERS)

    def same(candidate, numbers):
        if any(leaves(child) for _, _, _, body in candidate.values() for block in all_blocks(body) for child in block[:-1]):
            return False
        with tempfile.TemporaryDirectory(prefix='ownership-') as work:
            try:
                found = examine(candidate, work, backends, numbers)
            except (AssertionError, AttributeError, KeyError, IndexError, TypeError, ValueError, Leave):
                return False  # no program: a name or a value that the removed part gave is missing
        return found is not None and found[0] == finding

    for number in NUMBERS:
        if same(program, (number,)):
            numbers = (number,)
            break
    changed = True
    while changed and time.monotonic() < end:
        changed = False
        for name in list(program):
            candidate = {key: value for key, value in program.items() if key != name}
            if name != 'drive' and not re.search(rf"'{name}'", repr(candidate)) and same(candidate, numbers):
                program, changed = candidate, True
                continue
            for index in range(len(program[name][0])):
                candidate = without_parameter(program, name, index)
                if same(candidate, numbers):
                    program, changed = candidate, True
                    break
            progress = True
            while progress and time.monotonic() < end:
                progress = False
                *head, body = program[name]
                for other in smaller(body):
                    candidate = {**program, name: (*head, other)}
                    if same(candidate, numbers):
                        program, progress, changed = candidate, True, True
                        break
                    if time.monotonic() > end:
                        break
    return program, numbers


def all_blocks(body):
    yield body
    for node in body:
        for block in blocks(node):
            yield from all_blocks(block)


def report(seed, kind, detail, reduce, seconds=120):
    print(f'FINDING seed {seed}: {kind}\n  {detail}', flush=True)
    if not reduce:
        return
    backend = kind.split(':')[0]
    program, numbers = shrink(generate(seed), kind, [backend] if backend in BACKENDS else [], seconds)
    print(source({'': program}, numbers) + f'// {judge(program, numbers)}', flush=True)


def use_tree(tree, records=False):
    """Take the compiler of another checkout, in this process."""
    global ROOT, RECORDS
    RECORDS = RECORDS or records
    ROOT = Path(tree).resolve()
    sys.path.insert(0, str(ROOT))


def campaign(seeds, jobs, tree=ROOT, everywhere=False, wait_above=None, progress=None, few=BATCH):
    """Run the seeds; returns (counts, findings, {seed: (model, code)}).

    Each group of seeds runs on native with sanitizers and one of SHARED in turn, or on all of them;
    few limits how many programs of a group go to a shared one.
    """
    groups = [seeds[index:index + BATCH] for index in range(0, len(seeds), BATCH)]
    targets = [('native', *(SHARED if everywhere else SHARED[index % len(SHARED):][:1])) for index in range(len(groups))]
    counts, findings, outcomes = collections.Counter(), [], {}
    if jobs == 1:
        use_tree(tree)
        results = map(run_group, groups, targets, [few] * len(groups))
    else:
        pool = ProcessPoolExecutor(jobs, initializer=use_tree, initargs=(tree, RECORDS))
        results = pool.map(run_group, groups, targets, [few] * len(groups), buffersize=jobs)
    for done, (count, found, outcome) in enumerate(results, 1):
        counts += count
        findings += found
        outcomes |= outcome
        if progress:
            progress(done * BATCH, found)
        while wait_above is not None and os.getloadavg()[0] > wait_above:
            time.sleep(5)
    if jobs != 1:
        pool.shutdown()
    return counts, findings, outcomes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--seeds', default='0:200', help='START:STOP')
    parser.add_argument('--seed', type=int, help='print one program, the model and the finding')
    parser.add_argument('--shrink', action='store_true', help='reduce the finding of --seed, or one of each kind of --seeds')
    parser.add_argument('--jobs', type=int, default=1)
    parser.add_argument('--tree', type=Path, default=ROOT, help='checkout whose compiler is tested (default: this one)')
    parser.add_argument('--everywhere', action='store_true', help='run each group on every backend, not on one of the shared ones in turn')
    parser.add_argument('--max-load', type=float, help='pause while the load average is above this')
    parser.add_argument('--report', type=Path, help='write counts, findings and the outcome of each seed as JSON')
    parser.add_argument('--records', action='store_true', help='records with a reference field in every program, not in some')
    args = parser.parse_args(argv)
    global RECORDS
    RECORDS = RECORDS or args.records
    if args.seed is not None:
        use_tree(args.tree)
        program = generate(args.seed)
        with tempfile.TemporaryDirectory(prefix='ownership-') as work:
            finding = examine(program, work, BACKENDS)
            code = check(source({'': program}), work)[:2]
        if not args.shrink:
            print(source({'': program}))
        print('// model:', judge(program)[0], judge(program)[1] if judge(program)[0] == 'wrong' else '', '| compiler:', *code)
        if finding:
            report(args.seed, *finding, args.shrink)
        return 1 if finding else 0
    first, last = map(int, args.seeds.split(':'))
    started, seeds = time.monotonic(), range(first, last)
    counts, findings, outcomes = campaign(seeds, args.jobs, args.tree, args.everywhere, args.max_load,
                                          lambda _, found: [print(f'FINDING seed {seed}: {kind}: {detail}', flush=True)
                                                            for seed, kind, detail in found])
    for name, count in sorted(counts.items()):
        print(f'{count:7} {name}')
    print(f'{len(seeds)} programs, {len(findings)} findings, {time.monotonic() - started:.0f} s')
    if args.report:
        args.report.write_text(json.dumps({'tree': str(args.tree), 'seeds': args.seeds, 'counts': counts,
                                           'findings': findings, 'outcomes': outcomes}, indent=1) + '\n')
    use_tree(args.tree)
    kinds = {}
    for seed, kind, detail in findings:
        kinds.setdefault(kind, (seed, kind, detail))
    for finding in kinds.values() if args.shrink else ():  # one of each kind
        report(*finding, args.shrink)
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
