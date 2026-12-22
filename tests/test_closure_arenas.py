"""A closure whose arena ends first is E230, in both forms an own fn is lowered to.

`SCALAR` becomes a code word and an environment pointer, `OWNER` an enum of
environment buffers (closures_escaping.py); arena_provenance follows both.
"""
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

SCALAR = {'OWN': 'own fn(i32) -> i32', 'RET': 'i32', 'ARG': '2',
          'LITERAL': 'fn [copy k](x: i32) -> i32 { return x * k }'}
OWNER = {'OWN': 'own fn([]u8) -> usize', 'RET': 'usize', 'ARG': '"ab"',
         'LITERAL': 'fn [copy k](x: []u8) -> usize { return x.len * k }'}

PRELUDE = '''import "base:mem"
error Error { include mem.ArenaError, include task.Error, Large = "large" }
type Holder { f: OWN }
enum Work { Idle, Run(OWN) }
fn peek(f: ref OWN) -> RET { return f(ARG) }
fn keep(f: OWN) -> OWN { return move f }
fn keep_any(comptime T: Type, value: T) -> T { return move value }
fn unpack(h: Holder) -> OWN {
    let Holder { f } = move h
    return move f
}
fn wrap(f: OWN) -> Work { return Work.Run(move f) }
fn row(f: OWN) -> [1]OWN { return [1]OWN { move f } }
fn tried(f: OWN, k: RET) -> Error!OWN {
    if k > 5 { fail Error.Large }
    return move f
}
fn put(h: mut Holder, f: OWN) { h.f = move f }
fn held(h: ref Holder) -> ref OWN { return ref h.f }
fn add(all: mut Buffer(Holder), f: OWN) -> Error!void { try buffer.push(mut all, Holder { f: move f }) }
fn through(f: OWN, g: ref fn(OWN) -> OWN) -> OWN { return g(move f) }
'''

# How a closure travels before the reset: the statements, and the place to call.
CARRIERS = {
    'local': ('let f = MAKE', 'f'),
    'function': ('let f = keep(MAKE)', 'f'),
    'record': ('let h = Holder { f: MAKE }\n    let f = ref h.f', 'f'),
    'generic function': ('let h = keep_any(Holder { f: MAKE })\n    let f = ref h.f', 'f'),
    'pattern': ('let f = unpack(Holder { f: MAKE })', 'f'),
    'array': ('let all = row(MAKE)\n    let f = ref all[0]', 'f'),
    'buffer': ('mut all = try buffer.reserve(Holder, mut heap, 1)\n    try add(mut all, MAKE)\n    let f = ref all[0].f', 'f'),
    'try': ('let f = try tried(MAKE, k)', 'f'),
    'catch': ('let f = MAKE_FALLIBLE catch return', 'f'),
    'fallback': ('mut other = try arena(mut heap, 64)\n    let g = MAKE\n    let f = closure_in(mut other, LITERAL) catch move g', 'f'),
    'out parameter': ('mut other = try arena(mut heap, 64)\n    mut h = Holder { f: try closure_in(mut other, LITERAL) }\n'
                      '    put(mut h, MAKE)\n    let f = ref h.f', 'f'),
    'returned view': ('let h = Holder { f: MAKE }\n    let f = held(ref h)', 'f'),
    'closure parameter': ('let f = through(MAKE, fn (g) { return move g })', 'f'),
    'capture': ('mut other = try arena(mut heap, 256)\n    let inner = MAKE\n'
                '    let f = try closure_in(mut other, fn [move inner](x: i64) -> i64 { return x + inner(ARG) as i64 })', 'f', '1'),
}

# Other ways the arena ends first; `//!` marks the line E230 points at.
ENDINGS = {
    'reset in a branch': '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut space = try arena(mut heap, 64)
    let f = MAKE
    if k > 1 { arena_reset(mut space) } //!
    print(f(ARG))
}''',
    'reset in a loop': '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut space = try arena(mut heap, 64)
    let f = MAKE
    for i in 0..3 {
        print(f(ARG))
        arena_reset(mut space) //!
    }
}''',
    'payload': '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut space = try arena(mut heap, 64)
    let work = wrap(MAKE)
    arena_reset(mut space) //!
    match borrow work {
        Work.Run(f) { print(f(ARG)) }
        Work.Idle { print(0) }
    }
}''',
    'element of a loop': '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut space = try arena(mut heap, 64)
    let all = [1]Holder { Holder { f: MAKE } }
    for h in all {
        arena_reset(mut space) //!
        print(peek(ref h.f))
    }
}''',
    'reset between spawns': '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut space = try arena(mut heap, 64)
    let f = MAKE
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let a = try spawn tasks, peek(ref f)
        print(try task.join(move a))
        arena_reset(mut space) //!
        let b = try spawn tasks, peek(ref f)
        print(try task.join(move b))
    }
}''',
    'end of a block': '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut other = try arena(mut heap, 64)
    mut h = Holder { f: try closure_in(mut other, LITERAL) }
    if k > 1 {
        mut space = try arena(mut heap, 64)
        h.f = MAKE //!
    }
    print(peek(ref h.f))
}''',
    'end of a block, through a call': '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut other = try arena(mut heap, 64)
    mut h = Holder { f: try closure_in(mut other, LITERAL) }
    if k > 1 {
        mut space = try arena(mut heap, 64)
        put(mut h, MAKE) //!
    }
    print(peek(ref h.f))
}''',
    'end of a block, in a buffer': '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut all = try buffer.reserve(Holder, mut heap, 2)
    if k > 1 {
        mut space = try arena(mut heap, 64)
        try buffer.push(mut all, Holder { f: MAKE }) //!
    }
    print(peek(ref all[0].f))
}''',
    'store through a parameter': '''fn fill(h: mut Holder, k: RET) -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    h.f = MAKE //!
}
fn main() { print(1) }''',
    'return': '''fn made(k: RET) -> Error!OWN {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    return MAKE //!
}
fn main() { print(1) }''',
    'return in a record': '''fn made(k: RET) -> Error!Holder {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    let h = Holder { f: MAKE }
    return move h //!
}
fn main() { print(1) }''',
    'return through a call': '''fn made(k: RET) -> Error!OWN {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    return keep(MAKE) //!
}
fn main() { print(1) }''',
    'return in a closure of another arena': '''fn made(other: mut Arena, k: RET) -> Error!own fn(i64) -> i64 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    let f = MAKE
    return try closure_in(mut other, fn [move f](x: i64) -> i64 { return x + f(ARG) as i64 }) //!
}
fn main() { print(1) }''',
    'arena over a local array, returned': '''fn made(k: RET) -> Error!OWN {
    mut bytes = [128]u8 { repeat 0 }
    mut space = try arena_from_slice(mut bytes)
    return MAKE //!
}
fn main() { print(1) }''',
    'arena over a local array, reset': '''fn main() -> Error!void {
    let k: RET = 3
    mut bytes = [128]u8 { repeat 0 }
    mut space = try arena_from_slice(mut bytes)
    let f = keep(MAKE)
    arena_reset(mut space) //!
    print(f(ARG))
}''',
}

# What the language does not let an arena do at all, so no closure can meet it.
IMPOSSIBLE = {
    'reset by a callee': ('E172', 'fn wipe(space: mut Arena) { arena_reset(mut space) }\nfn main() { print(1) }'),
    'reset by a closure': ('E172', '''import "base:mem"
error Error { include mem.ArenaError }
fn run(g: ref fn(i32)) { g(1) }
fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    run(fn [mut space](i) { arena_reset(mut space) })
}'''),
    'reset in a defer': ('E172', '''import "base:mem"
error Error { include mem.ArenaError }
fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    defer arena_reset(mut space)
}'''),
    'move into a function': ('E172', 'fn end(space: Arena) { }\nfn main() { print(1) }'),
    'move a borrowed arena into a record': ('E160', 'type Box { space: Arena }\nfn pack(space: mut Arena) { let b = Box { space: move space } }\nfn main() { print(1) }'),
    'a new arena in its place': ('E160', '''import "base:mem"
error Error { include mem.ArenaError }
fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    space = try arena(mut heap, 64)
}'''),
}


def fault(source):
    """(code, line, hint) of the first diagnostic, or None."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'main.crk'
        path.write_text(source)
        try:
            result = compile_path(path)
            if not result[2]:
                lower(result[1])
                return None
            found = result[2][0]
        except Fault as error:
            found = error.diagnostic
    return found.code, found.token.line, found.hint


def spell(text, form):
    text = text.replace('MAKE_FALLIBLE', 'closure_in(mut space, LITERAL)').replace('MAKE', 'try closure_in(mut space, LITERAL)')
    for name, spelling in form.items():
        text = text.replace(name, spelling)
    return text


def forms(table):
    return [(name, entry, label, form) for name, entry in table.items()
            for label, form in (('pointer', SCALAR), ('owner', OWNER))]


class ClosureArenaTests(unittest.TestCase):
    def test_a_reset_is_followed_through_every_carrier(self):
        for name, (carry, place, *argument), label, form in forms(CARRIERS):
            with self.subTest(name, form=label):
                argument = argument[0] if argument else 'ARG'
                before = spell(PRELUDE + f'''fn main() -> Error!void {{
    mut heap = system_allocator()
    let k: RET = 3
    mut space = try arena(mut heap, 64)
    {carry}
''', form)
                after = spell(f'    print({place}({argument}))\n}}\n', form)
                self.assertIsNone(fault(before + after))
                line = before.count('\n') + 1
                code, at, hint = fault(before + '    arena_reset(mut space)\n' + after)
                self.assertEqual((code, at), ('E230', line))
                self.assertIn(f'used after the reset on line {line + 1}', hint)

    def test_an_arena_that_ends_first(self):
        for name, body, label, form in forms(ENDINGS):
            with self.subTest(name, form=label):
                source = spell(PRELUDE + body + '\n', form)
                line = next(i for i, text in enumerate(source.splitlines(), 1) if text.endswith('//!'))
                self.assertEqual(fault(source)[:2], ('E230', line))

    def test_an_arena_made_after_the_place_it_fills(self):
        for label, form in (('pointer', SCALAR), ('owner', OWNER)):
            with self.subTest(form=label):
                source = spell('''import "base:mem"
error Error { include mem.ArenaError }
type Holder { f: OWN }
fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut other = try arena(mut heap, 64)
    mut h = Holder { f: try closure_in(mut other, LITERAL) }
    mut space = try arena(mut heap, 64)
    h.f = MAKE
}
''', form)
                self.assertEqual(fault(source), ('E230', 10, 'Make space before h.'))

    def test_what_an_arena_cannot_do(self):
        for name, (code, source) in IMPOSSIBLE.items():
            with self.subTest(name):
                self.assertEqual(fault(source + '\n')[0], code)

    def test_an_owner_destroyed_after_the_reset_says_so(self):
        source = spell(PRELUDE + '''fn main() -> Error!void {
    mut heap = system_allocator()
    let k: RET = 3
    mut space = try arena(mut heap, 64)
    let f = MAKE
    print(f(ARG))
    arena_reset(mut space)
}
''', OWNER)
        self.assertIsNone(fault(source))  # dropped at its last use
        early = source.replace('    arena_reset(mut space)\n}', '''}''').replace(
            '    print(f("ab"))', '    if k > 5 {\n        arena_reset(mut space)\n        return\n    }\n    print(f("ab"))')
        code, _, hint = fault(early)
        self.assertEqual(code, 'E230')
        self.assertIn('End the block that holds f', hint)


if __name__ == '__main__':
    unittest.main()
